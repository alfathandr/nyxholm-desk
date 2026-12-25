package aiquota

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"time"
)

const (
	defaultClaudeUA      = "claude-code/2.1.72"
	defaultCodexUA       = "codex_cli_rs/0.154.0"
	defaultAntigravityUA = "antigravity/hub/2.34.0 (aidev_client)"
)

func (s *Service) probe(ctx context.Context, provider string, creds Credentials) (Snapshot, error) {
	switch provider {
	case ProviderClaude:
		return s.fetchClaude(ctx, creds)
	case ProviderCodex:
		return s.fetchCodex(ctx, creds)
	case ProviderAntigravity:
		return s.fetchAntigravity(ctx, creds)
	case ProviderOpenCode:
		return s.fetchOpenCode(ctx, creds)
	default:
		return Snapshot{}, ErrInvalid
	}
}

func parseRetryAfter(h string) int {
	h = strings.TrimSpace(h)
	if h == "" {
		return 0
	}
	if n, err := strconv.Atoi(h); err == nil && n > 0 {
		return n
	}
	if t, err := http.ParseTime(h); err == nil {
		if d := int(time.Until(t).Seconds()); d > 0 {
			return d
		}
	}
	return 0
}

func clampPct(v float64) float64 {
	if math.IsNaN(v) || math.IsInf(v, 0) || v < 0 {
		return 0
	}
	if v > 100 {
		return 100
	}
	return math.Round(v*10) / 10
}

func parseTimestamp(v any) int64 {
	switch x := v.(type) {
	case float64:
		return normalizeUnixSeconds(x)
	case string:
		x = strings.TrimSpace(x)
		if x == "" {
			return 0
		}
		if t, err := time.Parse(time.RFC3339Nano, x); err == nil {
			return t.Unix()
		}
		if t, err := time.Parse(time.RFC3339, x); err == nil {
			return t.Unix()
		}
		if n, err := strconv.ParseFloat(x, 64); err == nil {
			return normalizeUnixSeconds(n)
		}
	}
	return 0
}

// ---- 1. Claude (api.anthropic.com/api/oauth/usage) ----

func (s *Service) fetchClaude(ctx context.Context, creds Credentials) (Snapshot, error) {
	if creds.AccessToken == "" {
		return Snapshot{}, ErrAuth
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, s.Endpoints.ClaudeUsageURL, nil)
	if err != nil {
		return Snapshot{}, err
	}
	ua := creds.UserAgent
	if ua == "" {
		ua = defaultClaudeUA
	}
	req.Header.Set("Authorization", "Bearer "+creds.AccessToken)
	req.Header.Set("anthropic-beta", "oauth-2025-04-20")
	req.Header.Set("User-Agent", ua)
	req.Header.Set("x-app", "cli")
	req.Header.Set("Accept", "application/json")

	resp, err := s.HTTP.Do(req) // #nosec G704 -- destination is constrained by egress allowlist
	if err != nil {
		return Snapshot{}, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	defer func() { _ = resp.Body.Close() }()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))

	switch resp.StatusCode {
	case http.StatusUnauthorized:
		return Snapshot{}, ErrAuth
	case http.StatusForbidden:
		return Snapshot{Plan: "Free", Subscribed: false, Windows: []QuotaWindow{}, FetchedAt: s.Now().Unix()}, nil
	case http.StatusTooManyRequests:
		return Snapshot{}, &RateLimitError{RetryAfter: parseRetryAfter(resp.Header.Get("Retry-After")), Message: "Claude usage API rate limited (429)"}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return Snapshot{}, fmt.Errorf("%w: Claude HTTP %d", ErrUpstream, resp.StatusCode)
	}

	var raw map[string]any
	if err := json.Unmarshal(body, &raw); err != nil {
		return Snapshot{}, fmt.Errorf("%w: invalid Claude response", ErrUpstream)
	}
	return parseClaudeSnapshot(raw, s.Now().Unix()), nil
}

func parseClaudeSnapshot(raw map[string]any, now int64) Snapshot {
	snap := Snapshot{Windows: []QuotaWindow{}, FetchedAt: now}
	parseBucket := func(key, label, group, kind string, winSec int64, v any) (QuotaWindow, bool) {
		m, ok := v.(map[string]any)
		if !ok || m == nil {
			return QuotaWindow{}, false
		}
		usedRaw, hasUsed := m["utilization"].(float64)
		if !hasUsed {
			return QuotaWindow{}, false
		}
		used := clampPct(usedRaw)
		reset := parseTimestamp(m["resets_at"])
		untouched := used == 0 && reset == 0
		return QuotaWindow{
			Key:              key,
			Label:            label,
			Group:            group,
			Kind:             kind,
			UsedPercent:      used,
			RemainingPercent: clampPct(100 - used),
			WindowSeconds:    winSec,
			ResetsAt:         reset,
			Untouched:        untouched,
			LimitReached:     used >= 100,
		}, true
	}

	if w, ok := parseBucket("five_hour", "5-hour session", "", KindSession5h, 5*3600, raw["five_hour"]); ok {
		snap.Windows = append(snap.Windows, w)
	}
	if w, ok := parseBucket("seven_day", "Weekly (all models)", "", KindWeekly, 7*86400, raw["seven_day"]); ok {
		snap.Windows = append(snap.Windows, w)
	}

	// Per-model weekly caps (seven_day_opus, seven_day_sonnet, or any other seven_day_*).
	modelKeys := make([]string, 0)
	for k := range raw {
		if strings.HasPrefix(k, "seven_day_") && raw[k] != nil {
			modelKeys = append(modelKeys, k)
		}
	}
	sort.Strings(modelKeys)
	for _, k := range modelKeys {
		suffix := strings.TrimPrefix(k, "seven_day_")
		name := titleWords(strings.ReplaceAll(suffix, "_", " "))
		if w, ok := parseBucket(k, name+" (weekly)", "Per-model", KindModel, 7*86400, raw[k]); ok {
			snap.Windows = append(snap.Windows, w)
		}
	}

	// Best-effort extra usage / overage details.
	if ex, ok := raw["extra_usage"].(map[string]any); ok && ex != nil {
		enabled, _ := ex["is_enabled"].(bool)
		if enabled {
			val := "Enabled"
			if used, ok := ex["used_credits"].(float64); ok {
				if lim, ok2 := ex["monthly_limit"].(float64); ok2 && lim > 0 {
					val = fmt.Sprintf("$%.2f / $%.2f", used/100, lim/100)
				} else {
					val = fmt.Sprintf("$%.2f used", used/100)
				}
			} else if util, ok := ex["utilization"].(float64); ok {
				val = fmt.Sprintf("%.0f%% used", clampPct(util))
			}
			snap.Extras = append(snap.Extras, ExtraDetail{Key: "extra_usage", Label: "Extra usage", Value: val, Tone: "info"})
		} else {
			snap.Extras = append(snap.Extras, ExtraDetail{Key: "extra_usage", Label: "Extra usage", Value: "Off", Tone: "neutral"})
		}
	}

	if tier := firstString(raw, "subscription_type", "plan", "tier"); tier != "" {
		snap.Plan = titleWords(strings.ReplaceAll(tier, "_", " "))
		snap.Subscribed = !strings.EqualFold(tier, "free")
	} else {
		// Paid Claude Pro/Max accounts return five_hour and/or seven_day windows.
		snap.Subscribed = len(snap.Windows) > 0
		if snap.Subscribed {
			snap.Plan = "Claude Pro/Max"
		} else {
			snap.Plan = "Free"
		}
	}
	return snap
}

// ---- 2. OpenAI Codex (chatgpt.com/backend-api/wham/usage) ----

func (s *Service) fetchCodex(ctx context.Context, creds Credentials) (Snapshot, error) {
	if creds.AccessToken == "" {
		return Snapshot{}, ErrAuth
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, s.Endpoints.CodexUsageURL, nil)
	if err != nil {
		return Snapshot{}, err
	}
	ua := creds.UserAgent
	if ua == "" {
		ua = defaultCodexUA
	}
	req.Header.Set("Authorization", "Bearer "+creds.AccessToken)
	req.Header.Set("User-Agent", ua)
	req.Header.Set("originator", "codex_cli_rs")
	req.Header.Set("Accept", "application/json")
	accountID := creds.AccountID
	if accountID == "" {
		accountID, _ = extractCodexJWTClaims(creds.AccessToken, "")
	}
	if accountID != "" {
		req.Header.Set("chatgpt-account-id", accountID)
	}

	resp, err := s.HTTP.Do(req) // #nosec G704 -- destination is constrained by egress allowlist
	if err != nil {
		return Snapshot{}, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	defer func() { _ = resp.Body.Close() }()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))

	switch resp.StatusCode {
	case http.StatusUnauthorized:
		return Snapshot{}, ErrAuth
	case http.StatusForbidden:
		return Snapshot{Plan: "Free", Subscribed: false, Windows: []QuotaWindow{}, FetchedAt: s.Now().Unix()}, nil
	case http.StatusTooManyRequests:
		return Snapshot{}, &RateLimitError{RetryAfter: parseRetryAfter(resp.Header.Get("Retry-After")), Message: "Codex usage API rate limited (429)"}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return Snapshot{}, fmt.Errorf("%w: Codex HTTP %d", ErrUpstream, resp.StatusCode)
	}

	var raw map[string]any
	if err := json.Unmarshal(body, &raw); err != nil {
		return Snapshot{}, fmt.Errorf("%w: invalid Codex response", ErrUpstream)
	}
	return parseCodexSnapshot(raw, s.Now().Unix()), nil
}

func parseCodexWindow(key, label, group, kind string, m map[string]any, now int64) (QuotaWindow, bool) {
	if m == nil {
		return QuotaWindow{}, false
	}
	usedRaw, ok := m["used_percent"].(float64)
	if !ok {
		return QuotaWindow{}, false
	}
	used := clampPct(usedRaw)
	winSec := int64(firstNumber(m, "limit_window_seconds"))
	reset := parseTimestamp(m["reset_at"])
	if reset == 0 {
		if after := int64(firstNumber(m, "reset_after_seconds")); after > 0 {
			reset = now + after
		}
	}
	untouched := used == 0 && (reset == 0 || (winSec > 0 && abs64(reset-(now+winSec)) <= 90))
	if untouched {
		reset = 0
	}
	return QuotaWindow{
		Key:              key,
		Label:            label,
		Group:            group,
		Kind:             kind,
		UsedPercent:      used,
		RemainingPercent: clampPct(100 - used),
		WindowSeconds:    winSec,
		ResetsAt:         reset,
		Untouched:        untouched,
		LimitReached:     used >= 100,
	}, true
}

func parseCodexSnapshot(raw map[string]any, now int64) Snapshot {
	snap := Snapshot{Windows: []QuotaWindow{}, FetchedAt: now}
	planType := strings.ToLower(strings.TrimSpace(firstString(raw, "plan_type")))
	if planType != "" {
		snap.Plan = "ChatGPT " + titleWords(strings.ReplaceAll(planType, "_", " "))
	}
	snap.Subscribed = planType != "" && planType != "free"

	if rl, ok := raw["rate_limit"].(map[string]any); ok && rl != nil {
		if pw, ok := rl["primary_window"].(map[string]any); ok {
			if w, ok := parseCodexWindow("primary", "5-hour limit", "", KindSession5h, pw, now); ok {
				if w.WindowSeconds > 0 && w.WindowSeconds != 5*3600 {
					w.Label = formatWindowDuration(w.WindowSeconds) + " limit"
				}
				snap.Windows = append(snap.Windows, w)
			}
		}
		if sw, ok := rl["secondary_window"].(map[string]any); ok {
			if w, ok := parseCodexWindow("secondary", "Weekly limit", "", KindWeekly, sw, now); ok {
				if w.WindowSeconds > 0 && w.WindowSeconds != 7*86400 {
					w.Label = formatWindowDuration(w.WindowSeconds) + " limit"
				}
				snap.Windows = append(snap.Windows, w)
			}
		}
		if planType == "" && len(snap.Windows) > 0 {
			snap.Subscribed = true
			snap.Plan = "Codex"
		}
		if reached, ok := rl["limit_reached"].(bool); ok {
			if reached {
				snap.Extras = append(snap.Extras, ExtraDetail{Key: "status", Label: "Limit status", Value: "Limit reached", Tone: "danger"})
			} else if allowed, ok2 := rl["allowed"].(bool); ok2 && allowed {
				snap.Extras = append(snap.Extras, ExtraDetail{Key: "status", Label: "Limit status", Value: "Allowed", Tone: "success"})
			}
		}
	}

	// Additional rate limits (e.g. Luna Reserve / gpt-reserve pool).
	if addList, ok := raw["additional_rate_limits"].([]any); ok {
		for idx, item := range addList {
			m, ok := item.(map[string]any)
			if !ok {
				continue
			}
			name := firstString(m, "limit_name", "normal_model_slug", "metered_feature")
			if name == "" {
				name = fmt.Sprintf("Reserve %d", idx+1)
			}
			label := titleWords(strings.ReplaceAll(strings.ReplaceAll(name, "-", " "), "_", " "))
			if arl, ok := m["rate_limit"].(map[string]any); ok {
				if pw, ok := arl["primary_window"].(map[string]any); ok {
					if w, ok := parseCodexWindow("add_"+name, label, "Additional", KindReserve, pw, now); ok {
						snap.Windows = append(snap.Windows, w)
					}
				}
			}
		}
	}

	// Credits & spend control (best-effort).
	if cred, ok := raw["credits"].(map[string]any); ok && cred != nil {
		if unl, _ := cred["unlimited"].(bool); unl {
			snap.Extras = append(snap.Extras, ExtraDetail{Key: "credits", Label: "Credits", Value: "Unlimited", Tone: "success"})
		} else if has, _ := cred["has_credits"].(bool); has {
			bal := firstString(cred, "balance")
			if bal == "" {
				if num, ok := cred["balance"].(float64); ok {
					bal = fmt.Sprintf("%.2f", num)
				}
			}
			if bal != "" {
				snap.Extras = append(snap.Extras, ExtraDetail{Key: "credits", Label: "Credits balance", Value: bal, Tone: "info"})
			}
		}
	}

	if snap.Plan == "" {
		if snap.Subscribed {
			snap.Plan = "Codex"
		} else {
			snap.Plan = "Free"
		}
	}
	return snap
}

// ---- 3. Antigravity (daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary) ----

func (s *Service) fetchAntigravity(ctx context.Context, creds Credentials) (Snapshot, error) {
	if creds.AccessToken == "" {
		return Snapshot{}, ErrAuth
	}
	project := strings.TrimSpace(creds.AccountID)
	if project == "" {
		project = "aicode-consumers"
	}
	ua := creds.UserAgent
	if ua == "" {
		ua = defaultAntigravityUA
	}
	urls := []string{s.Endpoints.AntigravityDailyURL}
	if s.Endpoints.AntigravityProdURL != "" && s.Endpoints.AntigravityProdURL != s.Endpoints.AntigravityDailyURL {
		urls = append(urls, s.Endpoints.AntigravityProdURL)
	}

	var lastErr error
	for idx, endpoint := range urls {
		snap, err := s.callAntigravityEndpoint(ctx, endpoint, creds.AccessToken, ua, project)
		if err == nil {
			// If daily returned empty groups on a subscribed check and prod exists, try prod fallback.
			if len(snap.Windows) == 0 && snap.Subscribed && idx+1 < len(urls) {
				continue
			}
			return snap, nil
		}
		if err == ErrAuth {
			return Snapshot{}, ErrAuth
		}
		if _, isRL := err.(*RateLimitError); isRL {
			return Snapshot{}, err
		}
		lastErr = err
	}
	if lastErr != nil {
		return Snapshot{}, lastErr
	}
	return Snapshot{Plan: "Free", Subscribed: false, Windows: []QuotaWindow{}, FetchedAt: s.Now().Unix()}, nil
}

func (s *Service) callAntigravityEndpoint(ctx context.Context, endpoint, token, ua, project string) (Snapshot, error) {
	payload, _ := json.Marshal(map[string]string{"project": project})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(payload))
	if err != nil {
		return Snapshot{}, err
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("User-Agent", ua)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")

	resp, err := s.HTTP.Do(req) // #nosec G704 -- destination is constrained by egress allowlist
	if err != nil {
		return Snapshot{}, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	defer func() { _ = resp.Body.Close() }()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))

	switch resp.StatusCode {
	case http.StatusUnauthorized:
		return Snapshot{}, ErrAuth
	case http.StatusForbidden:
		// Free consumer accounts return 403 on retrieveUserQuotaSummary.
		return Snapshot{Plan: "Free", Subscribed: false, Windows: []QuotaWindow{}, FetchedAt: s.Now().Unix()}, nil
	case http.StatusTooManyRequests:
		return Snapshot{}, &RateLimitError{RetryAfter: parseRetryAfter(resp.Header.Get("Retry-After")), Message: "Antigravity quota API rate limited (429)"}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return Snapshot{}, fmt.Errorf("%w: Antigravity HTTP %d", ErrUpstream, resp.StatusCode)
	}

	var raw map[string]any
	if err := json.Unmarshal(body, &raw); err != nil {
		return Snapshot{}, fmt.Errorf("%w: invalid Antigravity response", ErrUpstream)
	}
	return parseAntigravitySnapshot(raw, s.Now().Unix()), nil
}

func parseAntigravitySnapshot(raw map[string]any, now int64) Snapshot {
	snap := Snapshot{Windows: []QuotaWindow{}, FetchedAt: now}
	root := raw
	if inner, ok := raw["response"].(map[string]any); ok && inner != nil {
		root = inner
	}

	addBucket := func(groupName string, b map[string]any, idx int) {
		bid := firstString(b, "bucketId", "id", "name")
		if bid == "" {
			bid = fmt.Sprintf("bucket_%d", idx)
		}
		dname := firstString(b, "displayName", "label")
		if dname == "" {
			dname = titleWords(strings.ReplaceAll(strings.ReplaceAll(bid, "-", " "), "_", " "))
		}
		remFrac, hasRem := b["remainingFraction"].(float64)
		var used, rem float64
		if hasRem {
			rem = clampPct(remFrac * 100)
			used = clampPct(100 - rem)
		} else if usedFrac, ok := b["usedFraction"].(float64); ok {
			used = clampPct(usedFrac * 100)
			rem = clampPct(100 - used)
		} else {
			return
		}
		reset := parseTimestamp(b["resetTime"])
		if reset == 0 {
			reset = parseTimestamp(b["resetsAt"])
		}
		desc := firstString(b, "description")
		lower := strings.ToLower(bid + " " + dname)
		kind := KindOther
		var winSec int64
		switch {
		case strings.Contains(lower, "5h") || strings.Contains(lower, "5-hour") || strings.Contains(lower, "5 hour") || strings.Contains(lower, "session"):
			kind = KindSession5h
			winSec = 5 * 3600
		case strings.Contains(lower, "week") || strings.Contains(lower, "7d"):
			kind = KindWeekly
			winSec = 7 * 86400
		case strings.Contains(lower, "month"):
			kind = KindMonthly
			winSec = 30 * 86400
		}

		// Drop rolling placeholder countdown when bucket is untouched (100% remaining, no description, reset ~= now + full window).
		untouched := rem >= 99.99 && desc == "" && (reset == 0 || (winSec > 0 && abs64(reset-(now+winSec)) <= 90))
		if untouched {
			reset = 0
		}
		snap.Windows = append(snap.Windows, QuotaWindow{
			Key:              bid,
			Label:            dname,
			Group:            groupName,
			Kind:             kind,
			UsedPercent:      used,
			RemainingPercent: rem,
			WindowSeconds:    winSec,
			ResetsAt:         reset,
			Untouched:        untouched,
			LimitReached:     rem <= 0,
			Description:      desc,
		})
	}

	groupsSeen := make([]string, 0)
	if groups, ok := root["groups"].([]any); ok {
		for _, g := range groups {
			gm, ok := g.(map[string]any)
			if !ok {
				continue
			}
			gName := firstString(gm, "displayName", "name", "groupId")
			if gName == "" {
				gName = "Models"
			}
			groupsSeen = append(groupsSeen, gName)
			if buckets, ok := gm["buckets"].([]any); ok {
				for i, b := range buckets {
					if bm, ok := b.(map[string]any); ok {
						addBucket(gName, bm, i)
					}
				}
			}
		}
	} else if buckets, ok := root["buckets"].([]any); ok {
		for i, b := range buckets {
			if bm, ok := b.(map[string]any); ok {
				addBucket("Models", bm, i)
			}
		}
	}

	if paid, ok := root["paidTier"].(map[string]any); ok && paid != nil {
		if name := firstString(paid, "name", "displayName", "id"); name != "" {
			snap.Plan = name
			snap.Subscribed = true
		}
	}
	if !snap.Subscribed {
		snap.Subscribed = len(snap.Windows) > 0
		if snap.Subscribed {
			snap.Plan = "Google AI Pro/Ultra"
		} else {
			snap.Plan = "Free"
		}
	}
	if len(groupsSeen) > 0 {
		snap.Extras = append(snap.Extras, ExtraDetail{Key: "groups", Label: "Quota pools", Value: strings.Join(groupsSeen, " · "), Tone: "info"})
	}
	return snap
}

// ---- 4. OpenCode Go (opencode.ai/zen/go/v1/usage) ----

func (s *Service) fetchOpenCode(ctx context.Context, creds Credentials) (Snapshot, error) {
	key := creds.APIKey
	if key == "" {
		key = creds.AccessToken
	}
	if key == "" {
		return Snapshot{}, ErrAuth
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, s.Endpoints.OpenCodeUsageURL, nil)
	if err != nil {
		return Snapshot{}, err
	}
	req.Header.Set("Authorization", "Bearer "+key)
	req.Header.Set("Accept", "application/json")

	resp, err := s.HTTP.Do(req) // #nosec G704 -- destination is constrained by egress allowlist
	if err != nil {
		return Snapshot{}, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	defer func() { _ = resp.Body.Close() }()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))

	switch resp.StatusCode {
	case http.StatusUnauthorized:
		return Snapshot{}, ErrAuth
	case http.StatusForbidden, http.StatusNotFound:
		return Snapshot{Plan: "Inactive", Subscribed: false, Windows: []QuotaWindow{}, FetchedAt: s.Now().Unix()}, nil
	case http.StatusTooManyRequests:
		return Snapshot{}, &RateLimitError{RetryAfter: parseRetryAfter(resp.Header.Get("Retry-After")), Message: "OpenCode Go usage API rate limited (429)"}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return Snapshot{}, fmt.Errorf("%w: OpenCode HTTP %d", ErrUpstream, resp.StatusCode)
	}

	var raw map[string]any
	if err := json.Unmarshal(body, &raw); err != nil {
		return Snapshot{}, fmt.Errorf("%w: invalid OpenCode response", ErrUpstream)
	}
	return parseOpenCodeSnapshot(raw, s.Now().Unix()), nil
}

func parseOpenCodeSnapshot(raw map[string]any, now int64) Snapshot {
	snap := Snapshot{Windows: []QuotaWindow{}, FetchedAt: now}
	root := raw
	if d, ok := raw["data"].(map[string]any); ok && d != nil {
		root = d
	}

	parseWin := func(key, label, kind string, winSec int64, v any) (QuotaWindow, bool) {
		m, ok := v.(map[string]any)
		if !ok || m == nil {
			return QuotaWindow{}, false
		}
		var used float64
		switch {
		case isNum(m["usedPercent"]):
			used = clampPct(numOf(m["usedPercent"]))
		case isNum(m["used_percent"]):
			used = clampPct(numOf(m["used_percent"]))
		case isNum(m["percent"]):
			used = clampPct(numOf(m["percent"]))
		case isNum(m["utilization"]):
			used = clampPct(numOf(m["utilization"]))
		case isNum(m["usagePercent"]):
			used = clampPct(numOf(m["usagePercent"]))
		case isNum(m["remainingPercent"]):
			used = clampPct(100 - numOf(m["remainingPercent"]))
		case isNum(m["used"]) && isNum(m["limit"]) && numOf(m["limit"]) > 0:
			used = clampPct(numOf(m["used"]) / numOf(m["limit"]) * 100)
		default:
			return QuotaWindow{}, false
		}
		reset := parseTimestamp(m["resetsAt"])
		if reset == 0 {
			reset = parseTimestamp(m["resets_at"])
		}
		if reset == 0 {
			reset = parseTimestamp(m["resetAt"])
		}
		if reset == 0 {
			if inSec := int64(firstNumber(m, "resetInSec", "reset_in_sec", "resetInSeconds")); inSec > 0 {
				reset = now + inSec
			}
		}
		untouched := used == 0
		if untouched {
			reset = 0 // OpenCode returns a now+window placeholder at 0%
		}
		return QuotaWindow{
			Key:              key,
			Label:            label,
			Kind:             kind,
			UsedPercent:      used,
			RemainingPercent: clampPct(100 - used),
			WindowSeconds:    winSec,
			ResetsAt:         reset,
			Untouched:        untouched,
			LimitReached:     used >= 100,
		}, true
	}

	pick := func(names ...string) any {
		for _, n := range names {
			if v, ok := root[n]; ok && v != nil {
				return v
			}
		}
		return nil
	}

	if w, ok := parseWin("rolling", "5-hour rolling", KindSession5h, 5*3600, pick("rolling", "rollingUsage", "fiveHour", "five_hour", "5h")); ok {
		snap.Windows = append(snap.Windows, w)
	}
	if w, ok := parseWin("weekly", "Weekly", KindWeekly, 7*86400, pick("weekly", "weeklyUsage", "sevenDay", "seven_day", "7d")); ok {
		snap.Windows = append(snap.Windows, w)
	}
	if w, ok := parseWin("monthly", "Monthly", KindMonthly, 30*86400, pick("monthly", "monthlyUsage", "thirtyDay", "thirty_day", "30d")); ok {
		snap.Windows = append(snap.Windows, w)
	}

	// Fallback array format: { "windows": [ { "name": "rolling", ... } ] }
	if len(snap.Windows) == 0 {
		if arr, ok := root["windows"].([]any); ok {
			for i, item := range arr {
				m, ok := item.(map[string]any)
				if !ok {
					continue
				}
				name := strings.ToLower(firstString(m, "id", "name", "type", "window"))
				kind, label, sec := KindOther, titleWords(name), int64(0)
				switch {
				case strings.Contains(name, "roll") || strings.Contains(name, "5h"):
					kind, label, sec = KindSession5h, "5-hour rolling", 5*3600
				case strings.Contains(name, "week") || strings.Contains(name, "7d"):
					kind, label, sec = KindWeekly, "Weekly", 7*86400
				case strings.Contains(name, "month") || strings.Contains(name, "30d"):
					kind, label, sec = KindMonthly, "Monthly", 30*86400
				}
				if label == "" {
					label = fmt.Sprintf("Window %d", i+1)
				}
				if w, ok := parseWin(fmt.Sprintf("win_%d", i), label, kind, sec, m); ok {
					snap.Windows = append(snap.Windows, w)
				}
			}
		}
	}

	active, hasActive := root["active"].(bool)
	if hasActive && !active {
		snap.Subscribed = false
		snap.Plan = "Inactive"
	} else {
		snap.Subscribed = len(snap.Windows) > 0
		if plan := firstString(root, "plan", "tier"); plan != "" {
			snap.Plan = titleWords(plan)
		} else if snap.Subscribed {
			snap.Plan = "OpenCode Go"
		} else {
			snap.Plan = "Inactive"
		}
	}
	if bal, ok := root["balance"].(float64); ok {
		snap.Extras = append(snap.Extras, ExtraDetail{Key: "balance", Label: "Overflow balance", Value: fmt.Sprintf("$%.2f", bal), Tone: "info"})
	}
	return snap
}

func isNum(v any) bool {
	_, ok := v.(float64)
	return ok
}

func numOf(v any) float64 {
	n, _ := v.(float64)
	return n
}

func abs64(n int64) int64 {
	if n < 0 {
		return -n
	}
	return n
}

func titleWords(s string) string {
	parts := strings.Fields(s)
	for i, p := range parts {
		if len(p) > 0 {
			parts[i] = strings.ToUpper(p[:1]) + strings.ToLower(p[1:])
		}
	}
	return strings.Join(parts, " ")
}

func formatWindowDuration(sec int64) string {
	switch {
	case sec >= 86400 && sec%86400 == 0:
		d := sec / 86400
		if d == 7 {
			return "Weekly"
		}
		return fmt.Sprintf("%dd", d)
	case sec >= 3600 && sec%3600 == 0:
		return fmt.Sprintf("%d-hour", sec/3600)
	case sec >= 60:
		return fmt.Sprintf("%dm", sec/60)
	default:
		return fmt.Sprintf("%ds", sec)
	}
}

package tradingx

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"regexp"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/logx"
)

// MCPPath is the engine path of the Trading MCP endpoint.
const MCPPath = "/mcp/trading"

// Redacted replaces secret values in MCP responses.
const Redacted = "[disamarkan]"

var mcpForwardHeaders = []string{"Mcp-Session-Id", "MCP-Protocol-Version", "Accept", "Content-Type", "Last-Event-ID"}
var mcpReturnHeaders = []string{"Content-Type", "Mcp-Session-Id", "MCP-Protocol-Version", "Cache-Control", "Allow", "Retry-After"}

// ProxyMCP forwards one MCP request to the engine and streams the redacted response back. Client-provided
// X-Nyx-* headers are never forwarded; the scope and token id are set by the gateway. It returns the status
// written to the client (0 when nothing was written because the caller cancelled).
func (s *Service) ProxyMCP(w http.ResponseWriter, r *http.Request, scope, tokenID string, body []byte) int {
	var rd io.Reader
	if len(body) > 0 {
		rd = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(r.Context(), r.Method, s.baseURL.String()+MCPPath, rd)
	if err != nil {
		writeMCPError(w, http.StatusBadGateway)
		return http.StatusBadGateway
	}
	for _, h := range mcpForwardHeaders {
		if v := r.Header.Values(h); len(v) > 0 {
			req.Header[http.CanonicalHeaderKey(h)] = append([]string(nil), v...)
		}
	}
	req.Header.Set("X-Nyx-Mcp-Scope", scope)
	req.Header.Set("X-Nyx-Mcp-Token-Id", tokenID)

	resp, err := s.sseClient.Do(req) // #nosec G704 -- configured internal trading-engine URL
	if err != nil {
		if r.Context().Err() != nil {
			return 0
		}
		writeMCPError(w, http.StatusBadGateway)
		return http.StatusBadGateway
	}
	defer func() { _ = resp.Body.Close() }()

	// Streams may outlive the server-wide write timeout.
	_ = http.NewResponseController(w).SetWriteDeadline(time.Time{})

	ct := resp.Header.Get("Content-Type")
	mediaType := strings.ToLower(strings.TrimSpace(strings.SplitN(ct, ";", 2)[0]))
	isSSE := mediaType == "text/event-stream"
	isJSON := mediaType == "application/json" || strings.HasSuffix(mediaType, "+json")

	hdr := w.Header()
	for _, h := range mcpReturnHeaders {
		if v := resp.Header.Values(h); len(v) > 0 {
			hdr[http.CanonicalHeaderKey(h)] = append([]string(nil), v...)
		}
	}
	hdr.Set("X-Content-Type-Options", "nosniff")

	switch {
	case isSSE:
		hdr.Set("Cache-Control", "no-cache")
		hdr.Set("X-Accel-Buffering", "no")
		w.WriteHeader(resp.StatusCode)
		rc := http.NewResponseController(w)
		_ = rc.Flush() // works through wrappers that implement Unwrap
		br := bufio.NewReaderSize(resp.Body, 64<<10)
		for {
			line, rerr := br.ReadBytes('\n')
			if len(line) > 0 {
				if _, werr := w.Write(redactSSELine(line)); werr != nil {
					return resp.StatusCode
				}
				_ = rc.Flush()
			}
			if rerr != nil {
				return resp.StatusCode
			}
		}
	case isJSON:
		raw, rerr := io.ReadAll(io.LimitReader(resp.Body, 16<<20))
		if rerr != nil {
			writeMCPError(w, http.StatusBadGateway)
			return http.StatusBadGateway
		}
		out := RedactJSON(raw)
		hdr.Del("Content-Length")
		w.WriteHeader(resp.StatusCode)
		_, _ = w.Write(out)
		return resp.StatusCode
	default:
		w.WriteHeader(resp.StatusCode)
		_, _ = io.Copy(w, io.LimitReader(resp.Body, 16<<20))
		return resp.StatusCode
	}
}

func writeMCPError(w http.ResponseWriter, status int) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_, _ = w.Write([]byte(`{"jsonrpc":"2.0","id":null,"error":{"code":-32603,"message":"Trading engine tidak dapat dihubungi"}}`))
}

var (
	reMCPToken = regexp.MustCompile(`nyx_mcp_[A-Za-z0-9]{8,}`)
	reSecretKV = regexp.MustCompile(`(?i)(\\*"(?:api[_-]?key|api[_-]?secret)\\*"\s*:\s*\\*")([^"\\]+)`)
	rePhoneKV  = regexp.MustCompile(`(?i)(\\*"(?:phone|recipient|number)\\*"\s*:\s*\\*")(\+?[\d][\d \-]{8,22})`)
	secretKeys = map[string]bool{"apikey": true, "api_key": true, "apisecret": true, "api_secret": true, "api-key": true, "api-secret": true,
		"password": true, "passwd": true, "secret": true, "token": true, "accesstoken": true, "access_token": true, "refresh_token": true, "authorization": true}
	phoneKeys = map[string]bool{"phone": true, "recipient": true, "number": true}
	// idKeys hold broker or engine identifiers (e.g. positionId 628123456789012) that can look like a phone number.
	idKeys = map[string]bool{"id": true, "positionid": true, "position_id": true, "orderid": true, "order_id": true,
		"dealid": true, "deal_id": true, "ticket": true}
	nonDigitsRE = regexp.MustCompile(`\D`)
)

func isPhone(s string) bool {
	n := len(nonDigitsRE.ReplaceAllString(s, ""))
	if n < 10 || n > 15 {
		return false
	}
	return strings.Trim(s, "+0123456789 -") == ""
}

var (
	reDigitRun = regexp.MustCompile(`\+?\d+(?:@[cg]\.us)?`)
	// reSepMobile catches mobile numbers written with spaces or dashes, e.g. 0812-3456-7890 or +62 812 3456 7890.
	reSepMobile   = regexp.MustCompile(`(?:\+?62[\s-]?|0)8\d{2,3}[\s-]?\d{3,4}[\s-]?\d{3,5}`)
	reIDMobile    = regexp.MustCompile(`^(?:62|0)8\d{7,12}$`)
	reJIDDigitRun = regexp.MustCompile(`^\d{8,15}@[cg]\.us$`)
)

func isWordByte(b byte) bool {
	return b == '_' || b >= '0' && b <= '9' || b >= 'a' && b <= 'z' || b >= 'A' && b <= 'Z'
}

// MaskPhonesInText masks Indonesian mobile numbers (08..., 628..., +628...) and WhatsApp chat ids
// (digits@c.us) inside free text, e.g. a broker or OpenWA error that quotes the recipient.
// Prices, decimals, epochs and ids that do not look like an Indonesian mobile number are kept.
func MaskPhonesInText(s string) string {
	if s == "" {
		return s
	}
	s = maskSeparatedMobiles(s)
	idx := reDigitRun.FindAllStringIndex(s, -1)
	if len(idx) == 0 {
		return s
	}
	var b strings.Builder
	last := 0
	for _, m := range idx {
		start, end := m[0], m[1]
		if start > 0 && (isWordByte(s[start-1]) || s[start-1] == '.') {
			continue
		}
		if end < len(s) && (isWordByte(s[end]) || s[end] == '.' && end+1 < len(s) && s[end+1] >= '0' && s[end+1] <= '9') {
			continue
		}
		run := strings.TrimPrefix(s[start:end], "+")
		var masked string
		switch {
		case reJIDDigitRun.MatchString(run):
			masked = MaskWARecipient(run[:strings.IndexByte(run, '@')])
		case reIDMobile.MatchString(run):
			if strings.HasPrefix(run, "0") {
				run = "62" + run[1:]
			}
			masked = MaskWARecipient(run)
		default:
			continue
		}
		b.WriteString(s[last:start])
		b.WriteString(masked)
		last = end
	}
	if last == 0 {
		return s
	}
	b.WriteString(s[last:])
	return b.String()
}

// maskSeparatedMobiles masks mobile numbers that contain spaces or dashes between digit groups.
// Contiguous numbers are left to the digit-run pass in MaskPhonesInText.
func maskSeparatedMobiles(s string) string {
	idx := reSepMobile.FindAllStringIndex(s, -1)
	if len(idx) == 0 {
		return s
	}
	var b strings.Builder
	last := 0
	for _, m := range idx {
		start, end := m[0], m[1]
		raw := s[start:end]
		if !strings.ContainsAny(raw, " \t-") {
			continue
		}
		if start > 0 && (isWordByte(s[start-1]) || s[start-1] == '.' || s[start-1] == '-') {
			continue
		}
		if end < len(s) && (isWordByte(s[end]) || s[end] == '.' && end+1 < len(s) && s[end+1] >= '0' && s[end+1] <= '9') {
			continue
		}
		digits := nonDigitsRE.ReplaceAllString(raw, "")
		if strings.HasPrefix(digits, "0") {
			digits = "62" + digits[1:]
		}
		if !reIDMobile.MatchString(digits) {
			continue
		}
		b.WriteString(s[last:start])
		b.WriteString(MaskWARecipient(digits))
		last = end
	}
	if last == 0 {
		return s
	}
	b.WriteString(s[last:])
	return b.String()
}

// SanitizeFreeText removes secrets, tokens and phone numbers from text that leaves the gateway
// (WhatsApp messages, desk event API, delivery errors, logs).
func SanitizeFreeText(s string) string {
	return logx.Redact(redactText(s))
}

// redactText applies the pattern based redactions to free text (also JSON embedded in strings).
func redactText(s string) string {
	s = MaskPhonesInText(s)
	s = reMCPToken.ReplaceAllString(s, Redacted)
	s = reSecretKV.ReplaceAllString(s, "${1}"+Redacted)
	s = rePhoneKV.ReplaceAllStringFunc(s, func(m string) string {
		sub := rePhoneKV.FindStringSubmatch(m)
		if isPhone(sub[2]) {
			return sub[1] + Redacted
		}
		return m
	})
	return s
}

func redactValue(v any, key string) any {
	switch t := v.(type) {
	case map[string]any:
		for k, val := range t {
			t[k] = redactValue(val, strings.ToLower(k))
		}
		return t
	case []any:
		for i := range t {
			t[i] = redactValue(t[i], "")
		}
		return t
	case string:
		if secretKeys[key] && t != "" {
			return Redacted
		}
		if phoneKeys[key] && isPhone(t) {
			return Redacted
		}
		if idKeys[key] {
			return logx.Redact(reMCPToken.ReplaceAllString(reSecretKV.ReplaceAllString(t, "${1}"+Redacted), Redacted))
		}
		return logx.Redact(redactText(t))
	case json.Number:
		if phoneKeys[key] {
			if isPhone(t.String()) {
				return Redacted
			}
		}
		return t
	}
	return v
}

// RedactJSON masks known secret patterns in a JSON document. Invalid JSON falls back to text patterns.
// Documents without a match are returned byte for byte.
func RedactJSON(raw []byte) []byte {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var v any
	if err := dec.Decode(&v); err != nil || dec.More() {
		return []byte(redactText(string(raw)))
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return []byte(redactText(string(raw)))
	}
	before, _ := json.Marshal(v)
	v = redactValue(v, "")
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		return []byte(redactText(string(raw)))
	}
	after := bytes.TrimRight(buf.Bytes(), "\n")
	if bytes.Equal(before, after) {
		return raw
	}
	return append([]byte(nil), after...)
}

// redactSSELine redacts the payload of an SSE "data:" line; other lines pass unchanged.
func redactSSELine(line []byte) []byte {
	if !bytes.HasPrefix(line, []byte("data:")) {
		return line
	}
	nl := ""
	body := line[5:]
	if bytes.HasSuffix(body, []byte("\r\n")) {
		nl, body = "\r\n", body[:len(body)-2]
	} else if bytes.HasSuffix(body, []byte("\n")) {
		nl, body = "\n", body[:len(body)-1]
	}
	lead := ""
	if len(body) > 0 && body[0] == ' ' {
		lead, body = " ", body[1:]
	}
	red := RedactJSON(body)
	if bytes.Equal(red, body) {
		return line
	}
	red = bytes.ReplaceAll(red, []byte("\n"), nil)
	return []byte("data:" + lead + string(red) + nl)
}

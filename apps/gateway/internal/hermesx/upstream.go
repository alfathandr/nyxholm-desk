package hermesx

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"math/rand/v2"
	"net"
	"net/http"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// doHermesRequest retries transient reads and chat requests explicitly rejected with 429.
// Chat requests that may already have reached the agent are left to the caller because tools can have side effects.
func doHermesRequest(client *http.Client, req *http.Request, retryRateLimit bool) (*http.Response, error) {
	for attempt := 0; ; attempt++ {
		resp, err := client.Do(req) // #nosec G704 -- destination checked by the egress transport
		if attempt == 3 || req.Context().Err() != nil || !shouldRetryHermes(req.Method, resp, err, retryRateLimit) {
			return resp, err
		}
		delay := time.Second << attempt
		delay += rand.N(250 * time.Millisecond) // #nosec G404 -- backoff jitter, not cryptographic randomness
		if resp != nil {
			if retryAfter := hermesRetryAfter(resp.Header.Get("Retry-After")); retryAfter > 5*time.Second {
				return resp, err
			} else if retryAfter > delay {
				delay = retryAfter
			}
			_ = resp.Body.Close()
		}
		timer := time.NewTimer(delay)
		select {
		case <-timer.C:
		case <-req.Context().Done():
			timer.Stop()
			return nil, req.Context().Err()
		}
		if req.GetBody != nil {
			body, err := req.GetBody()
			if err != nil {
				return nil, err
			}
			req = req.Clone(req.Context())
			req.Body = body
		}
	}
}

func shouldRetryHermes(method string, resp *http.Response, err error, retryRateLimit bool) bool {
	if err != nil {
		var timeout net.Error
		return method == http.MethodGet && (errors.Is(err, syscall.ECONNRESET) || errors.As(err, &timeout) && timeout.Timeout())
	}
	if resp.StatusCode == http.StatusTooManyRequests {
		return method == http.MethodGet || retryRateLimit
	}
	return method == http.MethodGet && (resp.StatusCode == http.StatusBadGateway ||
		resp.StatusCode == http.StatusServiceUnavailable || resp.StatusCode == http.StatusGatewayTimeout)
}

func hermesRetryAfter(raw string) time.Duration {
	if seconds, err := strconv.Atoi(raw); err == nil && seconds >= 0 {
		return time.Duration(min(seconds, 60)) * time.Second
	}
	if until, err := http.ParseTime(raw); err == nil {
		return time.Until(until)
	}
	return 0
}

func redactJSON(body []byte, key string) []byte {
	if key == "" {
		return body
	}
	encoded, _ := json.Marshal(key)
	if !bytes.Contains(body, encoded[1:len(encoded)-1]) && !bytes.Contains(body, []byte(`\u`)) {
		return body
	}
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.UseNumber()
	var data any
	if err := decoder.Decode(&data); err != nil || !json.Valid(body) {
		return body
	}
	out, err := json.Marshal(redactValue(data, key))
	if err != nil {
		return body
	}
	return out
}

func redactValue(data any, key string) any {
	switch value := data.(type) {
	case string:
		return strings.ReplaceAll(value, key, "[redacted]")
	case []any:
		for i, item := range value {
			value[i] = redactValue(item, key)
		}
	case map[string]any:
		result := make(map[string]any, len(value))
		for name, item := range value {
			result[strings.ReplaceAll(name, key, "[redacted]")] = redactValue(item, key)
		}
		return result
	}
	return data
}

func upstreamHTTPError(status int, body []byte, key string) *UpstreamError {
	var detail string
	switch {
	case status >= 300 && status < 400:
		detail = "Hermes API redirected the request; use the dedicated API host and check reverse proxy routing"
	case status == http.StatusUnauthorized || status == http.StatusForbidden:
		detail = "Hermes Agent rejected the API key; check that the key belongs to the selected profile"
	case status == http.StatusNotFound:
		detail = "Hermes endpoint or profile is unavailable; check the API URL and profile slug"
	case status == http.StatusTooManyRequests:
		detail = "Hermes Agent is busy; try again shortly"
	case status == http.StatusBadGateway || status == http.StatusServiceUnavailable:
		detail = "Hermes upstream is unavailable; check the reverse proxy and gateway listener"
	case status == http.StatusGatewayTimeout:
		detail = "Hermes timed out; check the reverse proxy read timeout"
	default:
		detail = extractHermesError(body, status)
	}
	if key != "" {
		detail = strings.ReplaceAll(detail, key, "[redacted]")
	}
	if detail == "" {
		detail = fmt.Sprintf("Hermes returned HTTP %d", status)
	}
	return &UpstreamError{Status: status, Body: detail}
}

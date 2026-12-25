package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/r2x"
)

// r2Inline are the content types shown inline in the preview; everything else is a download.
var r2Inline = map[string]bool{"image/png": true, "image/jpeg": true, "image/gif": true, "image/webp": true, "application/pdf": true, "text/plain": true, "text/markdown": true, "application/json": true}

// serveR2 handles /v1/cloudflare/{cfid}/s3/… (R2 object browser, CF-05). rest starts after /v1/cloudflare/. Returns false when the path is not an S3 route.
func (f *Features) serveR2(w http.ResponseWriter, r *http.Request, rest string) bool {
	cfID, sub, ok := strings.Cut(rest, "/s3/")
	if !ok || cfID == "" || strings.Contains(cfID, "/") {
		return false
	}
	ctx := r.Context()
	stepUp := func() bool {
		if err := f.Auth.RequireOperationStepUp(ctx, r); err != nil {
			problem.Write(w, r, http.StatusForbidden, problem.CodeStepUpRequired, "Step-up verification required")
			return false
		}
		return true
	}
	bad := func() { problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request") }
	fail := func(err error) {
		switch {
		case errors.Is(err, r2x.ErrNoKeys):
			problem.Write(w, r, http.StatusConflict, "r2_keys_missing", "No R2 access keys saved")
		case errors.Is(err, r2x.ErrInvalid):
			bad()
		case errors.Is(err, r2x.ErrUpstream):
			problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "R2 is unavailable")
		default:
			problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
		}
	}
	decode := func(v any) bool { return json.NewDecoder(io.LimitReader(r.Body, 1<<20)).Decode(v) == nil }
	q := r.URL.Query()

	if sub == "keys" {
		switch r.Method {
		case http.MethodGet:
			id, has := f.R2.Keys(ctx, cfID)
			writeJSON(w, http.StatusOK, map[string]any{"configured": has, "accessKeyId": id})
		case http.MethodPut:
			if !stepUp() {
				return true
			}
			var in struct{ AccessKeyID, Secret string }
			if !decode(&in) {
				bad()
				return true
			}
			if err := f.R2.SetKeys(ctx, cfID, in.AccessKeyID, in.Secret); err != nil {
				fail(err)
				return true
			}
			f.record(ctx, "cloudflare.r2keys", "success", nil)
			w.WriteHeader(http.StatusNoContent)
		case http.MethodDelete:
			if !stepUp() {
				return true
			}
			_ = f.R2.DeleteKeys(ctx, cfID)
			w.WriteHeader(http.StatusNoContent)
		default:
			problem.MethodNotAllowed(w, r, "GET, PUT, DELETE")
		}
		return true
	}

	parts := strings.Split(sub, "/") // {account}/{bucket}/{action}[/…]
	if len(parts) < 3 {
		problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		return true
	}
	account, bucket, action := parts[0], parts[1], parts[2]
	key := q.Get("key")
	switch {
	case action == "list" && r.Method == http.MethodGet:
		l, err := f.R2.List(ctx, cfID, account, bucket, q.Get("prefix"), q.Get("token"))
		if err != nil {
			fail(err)
			return true
		}
		writeJSON(w, http.StatusOK, l)
	case action == "head" && r.Method == http.MethodGet:
		m, err := f.R2.Head(ctx, cfID, account, bucket, key)
		if err != nil {
			fail(err)
			return true
		}
		writeJSON(w, http.StatusOK, m)
	case action == "object" && r.Method == http.MethodGet:
		o, err := f.R2.Get(ctx, cfID, account, bucket, key, 0)
		if err != nil {
			fail(err)
			return true
		}
		defer func() { _ = o.Body.Close() }()
		ct := strings.ToLower(strings.TrimSpace(strings.Split(o.ContentType, ";")[0]))
		if r2Inline[ct] && q.Get("download") != "1" {
			w.Header().Set("Content-Type", ct)
		} else {
			w.Header().Set("Content-Type", "application/octet-stream")
			w.Header().Set("Content-Disposition", "attachment; filename*=UTF-8''"+urlName(key))
		}
		w.Header().Set("Content-Security-Policy", "sandbox")
		w.Header().Set("Cache-Control", "private, no-store")
		w.Header().Set("Content-Length", strconv.FormatInt(o.Size, 10))
		_, _ = io.Copy(w, o.Body) // #nosec G705 -- inline types are an allowlist of non-script types; everything else downloads
	case action == "copy" && r.Method == http.MethodPost:
		var in struct {
			From, To string
			Move     bool
		}
		if !decode(&in) {
			bad()
			return true
		}
		if err := f.R2.Copy(ctx, cfID, account, bucket, in.From, in.To, in.Move); err != nil {
			fail(err)
			return true
		}
		f.record(ctx, "cloudflare.r2.copy", "success", map[string]string{"bucket": bucket, "move": strconv.FormatBool(in.Move)})
		w.WriteHeader(http.StatusNoContent)
	case action == "delete" && r.Method == http.MethodPost:
		if !stepUp() {
			return true
		}
		var in struct{ Keys []string }
		if !decode(&in) {
			bad()
			return true
		}
		n, err := f.R2.Delete(ctx, cfID, account, bucket, in.Keys)
		if err != nil {
			fail(err)
			return true
		}
		f.record(ctx, "cloudflare.r2.delete", "success", map[string]string{"bucket": bucket, "objects": strconv.Itoa(n)})
		writeJSON(w, http.StatusOK, map[string]int{"deleted": n})
	case action == "presign" && r.Method == http.MethodPost:
		if !stepUp() {
			return true
		}
		var in struct {
			Key, Method string
			ExpiresSec  int
		}
		if !decode(&in) {
			bad()
			return true
		}
		u, err := f.R2.Presign(ctx, cfID, account, bucket, in.Key, in.Method, time.Duration(in.ExpiresSec)*time.Second)
		if err != nil {
			fail(err)
			return true
		}
		f.record(ctx, "cloudflare.r2.presign", "success", map[string]string{"bucket": bucket, "method": in.Method})
		writeJSON(w, http.StatusOK, map[string]string{"url": u})
	case action == "mpu" && len(parts) == 3 && r.Method == http.MethodPost:
		var in struct{ Key, ContentType string }
		if !decode(&in) {
			bad()
			return true
		}
		id, err := f.R2.MPUStart(ctx, cfID, account, bucket, in.Key, in.ContentType)
		if err != nil {
			fail(err)
			return true
		}
		writeJSON(w, http.StatusOK, map[string]string{"uploadId": id})
	case action == "mpu" && len(parts) >= 4:
		up := parts[3]
		switch {
		case len(parts) == 5 && r.Method == http.MethodPut:
			n, err := strconv.Atoi(parts[4])
			if err != nil || n < 1 || n > 10000 {
				bad()
				return true
			}
			body, err := io.ReadAll(io.LimitReader(r.Body, r2x.MaxPart+1))
			if err != nil {
				bad()
				return true
			}
			etag, err := f.R2.MPUPart(ctx, cfID, account, bucket, key, up, int32(n), body) // #nosec G109 G115 -- n is checked to 1..10000 above
			if err != nil {
				fail(err)
				return true
			}
			writeJSON(w, http.StatusOK, map[string]string{"etag": etag})
		case len(parts) == 4 && r.Method == http.MethodGet:
			ps, err := f.R2.MPUParts(ctx, cfID, account, bucket, key, up)
			if err != nil {
				fail(err)
				return true
			}
			writeJSON(w, http.StatusOK, map[string]any{"parts": ps})
		case len(parts) == 5 && parts[4] == "complete" && r.Method == http.MethodPost:
			var in struct{ Parts []r2x.Part }
			if !decode(&in) {
				bad()
				return true
			}
			if err := f.R2.MPUComplete(ctx, cfID, account, bucket, key, up, in.Parts); err != nil {
				fail(err)
				return true
			}
			f.record(ctx, "cloudflare.r2.upload", "success", map[string]string{"bucket": bucket})
			w.WriteHeader(http.StatusNoContent)
		case len(parts) == 4 && r.Method == http.MethodDelete:
			if err := f.R2.MPUAbort(ctx, cfID, account, bucket, key, up); err != nil {
				fail(err)
				return true
			}
			w.WriteHeader(http.StatusNoContent)
		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	default:
		problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
	}
	return true
}

func urlName(k string) string {
	i := strings.LastIndex(k, "/")
	name := k[i+1:]
	var b strings.Builder
	for _, c := range []byte(name) {
		switch {
		case c >= 'a' && c <= 'z', c >= 'A' && c <= 'Z', c >= '0' && c <= '9', c == '-', c == '_', c == '.':
			b.WriteByte(c)
		default:
			b.WriteString("%" + strings.ToUpper(strconv.FormatInt(int64(c)+256, 16)[1:]))
		}
	}
	return b.String()
}

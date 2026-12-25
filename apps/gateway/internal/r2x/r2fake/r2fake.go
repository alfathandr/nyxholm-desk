// Package r2fake is an in-memory S3 endpoint (path style) with the calls the R2 object browser needs: listing with a delimiter,
// get/put/head/copy/delete, multi-delete and multipart upload.
package r2fake

import (
	"crypto/md5" // #nosec G501 -- S3 ETags are MD5 by definition; test fake
	"encoding/hex"
	"encoding/xml"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

type object struct {
	data []byte
	ct   string
	mod  time.Time
}

// Server is the fake.
type Server struct {
	*httptest.Server
	mu      sync.Mutex
	buckets map[string]map[string]*object
	uploads map[string]map[int][]byte // uploadId -> part -> data
	upKey   map[string]string
	Seen    []string // access key ids seen in Authorization headers
}

// New starts a fake with bucket "assets" holding a few objects.
func New() *Server {
	s := &Server{}
	s.Reset()
	s.Server = httptest.NewServer(http.HandlerFunc(s.handle))
	return s
}

// Reset restores the seed data.
func (s *Server) Reset() {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	put := func(v, ct, _ string) *object { return &object{data: []byte(v), ct: ct, mod: now} }
	s.buckets = map[string]map[string]*object{"assets": {
		"logo.png": put("PNGDATA", "image/png", ""), "readme.txt": put("hello r2", "text/plain", ""), "docs/a.md": put("# A", "text/markdown", ""),
		"docs/b.md": put("# B", "text/markdown", ""), "img/2026/x.jpg": put("JPG", "image/jpeg", ""),
	}}
	s.uploads, s.upKey, s.Seen = map[string]map[int][]byte{}, map[string]string{}, nil
}

// Keys returns the object keys of a bucket (tests).
func (s *Server) Keys(bucket string) []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out []string
	for k := range s.buckets[bucket] {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

// Data returns an object's bytes.
func (s *Server) Data(bucket, key string) []byte {
	s.mu.Lock()
	defer s.mu.Unlock()
	if o := s.buckets[bucket][key]; o != nil {
		return o.data
	}
	return nil
}

func etag(b []byte) string { h := md5.Sum(b); return hex.EncodeToString(h[:]) } // #nosec G401

func xmlErr(w http.ResponseWriter, code int, c string) {
	w.Header().Set("Content-Type", "application/xml")
	w.WriteHeader(code)
	_, _ = fmt.Fprintf(w, `<?xml version="1.0"?><Error><Code>%s</Code><Message>%s</Message></Error>`, c, c)
}

func (s *Server) handle(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if a := r.Header.Get("Authorization"); strings.Contains(a, "Credential=") {
		s.Seen = append(s.Seen, strings.SplitN(strings.SplitN(a, "Credential=", 2)[1], "/", 2)[0])
	}
	path := strings.TrimPrefix(r.URL.Path, "/")
	bucket, key, _ := strings.Cut(path, "/")
	key, _ = url.PathUnescape(key)
	b := s.buckets[bucket]
	if b == nil {
		xmlErr(w, 404, "NoSuchBucket")
		return
	}
	q := r.URL.Query()
	switch {
	case r.Method == http.MethodGet && key == "" && q.Get("list-type") == "2":
		prefix, delim := q.Get("prefix"), q.Get("delimiter")
		type content struct {
			Key          string
			Size         int
			LastModified string
			ETag         string
		}
		var res struct {
			XMLName        xml.Name `xml:"ListBucketResult"`
			IsTruncated    bool
			Contents       []content
			CommonPrefixes []struct{ Prefix string }
		}
		keys := make([]string, 0, len(b))
		for k := range b {
			if strings.HasPrefix(k, prefix) {
				keys = append(keys, k)
			}
		}
		sort.Strings(keys)
		seen := map[string]bool{}
		for _, k := range keys {
			rest := strings.TrimPrefix(k, prefix)
			if delim != "" {
				if i := strings.Index(rest, delim); i >= 0 {
					p := prefix + rest[:i+1]
					if !seen[p] {
						seen[p] = true
						res.CommonPrefixes = append(res.CommonPrefixes, struct{ Prefix string }{p})
					}
					continue
				}
			}
			o := b[k]
			res.Contents = append(res.Contents, content{Key: k, Size: len(o.data), LastModified: o.mod.UTC().Format(time.RFC3339), ETag: `"` + etag(o.data) + `"`})
		}
		w.Header().Set("Content-Type", "application/xml")
		_ = xml.NewEncoder(w).Encode(res)
	case r.Method == http.MethodPost && q.Has("delete"):
		var in struct {
			Objects []struct{ Key string } `xml:"Object"`
		}
		_ = xml.NewDecoder(r.Body).Decode(&in)
		for _, o := range in.Objects {
			delete(b, o.Key)
		}
		w.Header().Set("Content-Type", "application/xml")
		_, _ = w.Write([]byte(`<?xml version="1.0"?><DeleteResult/>`))
	case r.Method == http.MethodPost && q.Has("uploads"):
		id := fmt.Sprintf("up-%d", len(s.uploads)+1)
		s.uploads[id], s.upKey[id] = map[int][]byte{}, key
		w.Header().Set("Content-Type", "application/xml")
		_, _ = fmt.Fprintf(w, `<?xml version="1.0"?><InitiateMultipartUploadResult><Bucket>%s</Bucket><Key>%s</Key><UploadId>%s</UploadId></InitiateMultipartUploadResult>`, bucket, key, id) // #nosec G705 -- test fake, XML for SDK clients
	case r.Method == http.MethodPut && q.Get("uploadId") != "":
		n, _ := strconv.Atoi(q.Get("partNumber"))
		data, _ := io.ReadAll(r.Body)
		if s.uploads[q.Get("uploadId")] == nil {
			xmlErr(w, 404, "NoSuchUpload")
			return
		}
		s.uploads[q.Get("uploadId")][n] = data
		w.Header().Set("ETag", `"`+etag(data)+`"`)
	case r.Method == http.MethodGet && q.Get("uploadId") != "":
		parts := s.uploads[q.Get("uploadId")]
		if parts == nil {
			xmlErr(w, 404, "NoSuchUpload")
			return
		}
		var ns []int
		for n := range parts {
			ns = append(ns, n)
		}
		sort.Ints(ns)
		var sb strings.Builder
		for _, n := range ns {
			fmt.Fprintf(&sb, `<Part><PartNumber>%d</PartNumber><ETag>"%s"</ETag><Size>%d</Size></Part>`, n, etag(parts[n]), len(parts[n]))
		}
		w.Header().Set("Content-Type", "application/xml")
		_, _ = fmt.Fprintf(w, `<?xml version="1.0"?><ListPartsResult><Bucket>%s</Bucket><Key>%s</Key><IsTruncated>false</IsTruncated>%s</ListPartsResult>`, bucket, key, sb.String()) // #nosec G705 -- test fake, XML for SDK clients
	case r.Method == http.MethodPost && q.Get("uploadId") != "":
		var in struct {
			Parts []struct {
				PartNumber int
				ETag       string
			} `xml:"Part"`
		}
		_ = xml.NewDecoder(r.Body).Decode(&in)
		up := s.uploads[q.Get("uploadId")]
		var all []byte
		for _, p := range in.Parts {
			d, ok := up[p.PartNumber]
			if !ok || `"`+etag(d)+`"` != p.ETag {
				xmlErr(w, 400, "InvalidPart")
				return
			}
			all = append(all, d...)
		}
		b[key] = &object{data: all, ct: "application/octet-stream", mod: time.Now()}
		delete(s.uploads, q.Get("uploadId"))
		w.Header().Set("Content-Type", "application/xml")
		_, _ = fmt.Fprintf(w, `<?xml version="1.0"?><CompleteMultipartUploadResult><Bucket>%s</Bucket><Key>%s</Key><ETag>"%s"</ETag></CompleteMultipartUploadResult>`, bucket, key, etag(all)) // #nosec G705 -- test fake, XML for SDK clients
	case r.Method == http.MethodDelete && q.Get("uploadId") != "":
		delete(s.uploads, q.Get("uploadId"))
		w.WriteHeader(204)
	case r.Method == http.MethodPut && r.Header.Get("X-Amz-Copy-Source") != "":
		src, _ := url.PathUnescape(strings.TrimPrefix(r.Header.Get("X-Amz-Copy-Source"), "/"))
		sb, sk, _ := strings.Cut(src, "/")
		o := s.buckets[sb][sk]
		if o == nil {
			xmlErr(w, 404, "NoSuchKey")
			return
		}
		b[key] = &object{data: append([]byte(nil), o.data...), ct: o.ct, mod: time.Now()}
		w.Header().Set("Content-Type", "application/xml")
		_, _ = fmt.Fprintf(w, `<?xml version="1.0"?><CopyObjectResult><ETag>"%s"</ETag></CopyObjectResult>`, etag(o.data)) // #nosec G705 -- test fake, XML for SDK clients
	case r.Method == http.MethodPut:
		data, _ := io.ReadAll(r.Body)
		b[key] = &object{data: data, ct: r.Header.Get("Content-Type"), mod: time.Now()}
		w.Header().Set("ETag", `"`+etag(data)+`"`)
	case r.Method == http.MethodHead || r.Method == http.MethodGet:
		o := b[key]
		if o == nil {
			xmlErr(w, 404, "NoSuchKey")
			return
		}
		data := o.data
		status := 200
		if rg := r.Header.Get("Range"); strings.HasPrefix(rg, "bytes=") {
			if from, err := strconv.Atoi(strings.TrimSuffix(strings.TrimPrefix(rg, "bytes="), "-")); err == nil && from < len(data) {
				data, status = data[from:], 206
			}
		}
		ct := o.ct
		if ct == "" {
			ct = "application/octet-stream"
		}
		w.Header().Set("Content-Type", ct)
		w.Header().Set("Content-Length", strconv.Itoa(len(data)))
		w.Header().Set("ETag", `"`+etag(o.data)+`"`)
		w.Header().Set("Last-Modified", o.mod.UTC().Format(http.TimeFormat))
		w.WriteHeader(status)
		if r.Method == http.MethodGet {
			_, _ = w.Write(data)
		}
	case r.Method == http.MethodDelete:
		delete(b, key)
		w.WriteHeader(204)
	default:
		xmlErr(w, 400, "NotImplemented")
	}
}

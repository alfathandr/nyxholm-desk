// Package r2x is the Cloudflare R2 object browser (blueprint CF-05): list, preview, download, copy/move, delete, presigned URLs and
// resumable multipart upload, over R2's S3 API with per-account keys that stay sealed on the gateway.
package r2x

import (
	"bytes"
	"context"
	"database/sql"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"sort"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/aws/aws-sdk-go-v2/service/s3/types"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
)

// Errors.
var (
	ErrNoKeys   = errors.New("r2x: no S3 keys saved for this account")
	ErrInvalid  = errors.New("r2x: invalid argument")
	ErrUpstream = errors.New("r2x: r2 unavailable")
)

var (
	accountRe = regexp.MustCompile(`^[a-f0-9]{32}$`)
	bucketRe  = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$`)
)

// MaxPart bounds one multipart part sent through the gateway.
const MaxPart = 16 << 20

// Service holds keys and talks to R2.
type Service struct {
	DB   *sql.DB
	Env  *crypto.Envelope
	HTTP *http.Client
	// EndpointOverride replaces https://<account>.r2.cloudflarestorage.com (tests, e2e fake).
	EndpointOverride string
	Now              func() time.Time
}

// New returns a Service.
func New(db *sql.DB, env *crypto.Envelope, hc *http.Client) *Service {
	return &Service{DB: db, Env: env, HTTP: hc, Now: time.Now}
}

func aad(id string) []byte { return []byte("r2:" + id) }

func (s *Service) exists(ctx context.Context, cfID string) bool {
	var n int
	return s.DB.QueryRowContext(ctx, `SELECT 1 FROM cf_accounts WHERE id=?`, cfID).Scan(&n) == nil
}

// SetKeys stores the S3 key pair of a Cloudflare entry, sealed.
func (s *Service) SetKeys(ctx context.Context, cfID, accessKeyID, secret string) error {
	accessKeyID, secret = strings.TrimSpace(accessKeyID), strings.TrimSpace(secret)
	if len(accessKeyID) < 16 || len(accessKeyID) > 128 || len(secret) < 32 || len(secret) > 256 || !s.exists(ctx, cfID) {
		return ErrInvalid
	}
	enc, err := s.Env.Seal([]byte(secret), aad(cfID))
	if err != nil {
		return err
	}
	_, err = s.DB.ExecContext(ctx, `INSERT INTO cf_r2_keys(cf_id,access_key_id,enc_secret,created_at) VALUES(?,?,?,?)
		ON CONFLICT(cf_id) DO UPDATE SET access_key_id=excluded.access_key_id, enc_secret=excluded.enc_secret`, cfID, accessKeyID, enc, s.Now().Unix())
	return err
}

// Keys reports whether keys exist (never the secret).
func (s *Service) Keys(ctx context.Context, cfID string) (string, bool) {
	var id string
	if s.DB.QueryRowContext(ctx, `SELECT access_key_id FROM cf_r2_keys WHERE cf_id=?`, cfID).Scan(&id) != nil {
		return "", false
	}
	return id, true
}

// DeleteKeys forgets the keys.
func (s *Service) DeleteKeys(ctx context.Context, cfID string) error {
	_, err := s.DB.ExecContext(ctx, `DELETE FROM cf_r2_keys WHERE cf_id=?`, cfID)
	return err
}

func (s *Service) client(ctx context.Context, cfID, account string) (*s3.Client, error) {
	if !accountRe.MatchString(account) {
		return nil, ErrInvalid
	}
	var id string
	var enc []byte
	err := s.DB.QueryRowContext(ctx, `SELECT access_key_id,enc_secret FROM cf_r2_keys WHERE cf_id=?`, cfID).Scan(&id, &enc)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, ErrNoKeys
	}
	if err != nil {
		return nil, err
	}
	sec, err := s.Env.Open(enc, aad(cfID))
	if err != nil {
		return nil, err
	}
	ep := s.EndpointOverride
	if ep == "" {
		ep = fmt.Sprintf("https://%s.r2.cloudflarestorage.com", account)
	}
	return s3.New(s3.Options{
		BaseEndpoint: aws.String(ep), Region: "auto", UsePathStyle: true, HTTPClient: s.HTTP,
		Credentials:                aws.NewCredentialsCache(credentials.NewStaticCredentialsProvider(id, string(sec), "")),
		RequestChecksumCalculation: aws.RequestChecksumCalculationWhenRequired, ResponseChecksumValidation: aws.ResponseChecksumValidationWhenRequired,
		RetryMaxAttempts: 2,
	}), nil
}

func validBucket(b string) bool { return bucketRe.MatchString(b) }
func validKey(k string) bool {
	if k == "" || len(k) > 1024 {
		return false
	}
	for _, r := range k {
		if r < 0x20 || r == 0x7f {
			return false
		}
	}
	return true
}

// Entry is one listed object.
type Entry struct {
	Key      string `json:"key"`
	Size     int64  `json:"size"`
	Modified int64  `json:"modified"`
	ETag     string `json:"etag,omitempty"`
}

// Listing is one page of a virtual-folder listing.
type Listing struct {
	Folders []string `json:"folders"`
	Objects []Entry  `json:"objects"`
	Next    string   `json:"next,omitempty"`
}

// List returns one page (up to 200) below prefix, with "/" as the folder delimiter.
func (s *Service) List(ctx context.Context, cfID, account, bucket, prefix, token string) (Listing, error) {
	if !validBucket(bucket) || len(prefix) > 1024 {
		return Listing{}, ErrInvalid
	}
	c, err := s.client(ctx, cfID, account)
	if err != nil {
		return Listing{}, err
	}
	in := &s3.ListObjectsV2Input{Bucket: &bucket, Prefix: &prefix, Delimiter: aws.String("/"), MaxKeys: aws.Int32(200)}
	if token != "" {
		in.ContinuationToken = &token
	}
	out, err := c.ListObjectsV2(ctx, in)
	if err != nil {
		return Listing{}, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	res := Listing{Folders: []string{}, Objects: []Entry{}}
	for _, p := range out.CommonPrefixes {
		res.Folders = append(res.Folders, aws.ToString(p.Prefix))
	}
	for _, o := range out.Contents {
		e := Entry{Key: aws.ToString(o.Key), Size: aws.ToInt64(o.Size), ETag: strings.Trim(aws.ToString(o.ETag), `"`)}
		if o.LastModified != nil {
			e.Modified = o.LastModified.Unix()
		}
		res.Objects = append(res.Objects, e)
	}
	sort.Strings(res.Folders)
	if aws.ToBool(out.IsTruncated) {
		res.Next = aws.ToString(out.NextContinuationToken)
	}
	return res, nil
}

// Meta is object metadata.
type Meta struct {
	Key         string            `json:"key"`
	Size        int64             `json:"size"`
	ContentType string            `json:"contentType"`
	ETag        string            `json:"etag"`
	Modified    int64             `json:"modified"`
	Metadata    map[string]string `json:"metadata"`
}

// Head returns metadata.
func (s *Service) Head(ctx context.Context, cfID, account, bucket, key string) (Meta, error) {
	if !validBucket(bucket) || !validKey(key) {
		return Meta{}, ErrInvalid
	}
	c, err := s.client(ctx, cfID, account)
	if err != nil {
		return Meta{}, err
	}
	o, err := c.HeadObject(ctx, &s3.HeadObjectInput{Bucket: &bucket, Key: &key})
	if err != nil {
		return Meta{}, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	m := Meta{Key: key, Size: aws.ToInt64(o.ContentLength), ContentType: aws.ToString(o.ContentType), ETag: strings.Trim(aws.ToString(o.ETag), `"`), Metadata: o.Metadata}
	if o.LastModified != nil {
		m.Modified = o.LastModified.Unix()
	}
	return m, nil
}

// Object is an open object body.
type Object struct {
	Body        io.ReadCloser
	Size        int64
	ContentType string
}

// Get opens an object (optionally from a byte offset).
func (s *Service) Get(ctx context.Context, cfID, account, bucket, key string, offset int64) (*Object, error) {
	if !validBucket(bucket) || !validKey(key) || offset < 0 {
		return nil, ErrInvalid
	}
	c, err := s.client(ctx, cfID, account)
	if err != nil {
		return nil, err
	}
	in := &s3.GetObjectInput{Bucket: &bucket, Key: &key}
	if offset > 0 {
		in.Range = aws.String(fmt.Sprintf("bytes=%d-", offset))
	}
	o, err := c.GetObject(ctx, in)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	return &Object{Body: o.Body, Size: aws.ToInt64(o.ContentLength), ContentType: aws.ToString(o.ContentType)}, nil
}

// Copy copies (and with move deletes the source after a successful copy).
func (s *Service) Copy(ctx context.Context, cfID, account, bucket, from, to string, move bool) error {
	if !validBucket(bucket) || !validKey(from) || !validKey(to) || from == to {
		return ErrInvalid
	}
	c, err := s.client(ctx, cfID, account)
	if err != nil {
		return err
	}
	src := bucket + "/" + from
	if _, err := c.CopyObject(ctx, &s3.CopyObjectInput{Bucket: &bucket, Key: &to, CopySource: aws.String(urlPath(src))}); err != nil {
		return fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	if move {
		if _, err := c.DeleteObject(ctx, &s3.DeleteObjectInput{Bucket: &bucket, Key: &from}); err != nil {
			return fmt.Errorf("%w: %v", ErrUpstream, err)
		}
	}
	return nil
}

func urlPath(p string) string {
	var b strings.Builder
	for _, r := range []byte(p) {
		switch {
		case r >= 'a' && r <= 'z', r >= 'A' && r <= 'Z', r >= '0' && r <= '9', r == '-', r == '_', r == '.', r == '~', r == '/':
			b.WriteByte(r)
		default:
			fmt.Fprintf(&b, "%%%02X", r)
		}
	}
	return b.String()
}

// Delete removes up to 1000 keys.
func (s *Service) Delete(ctx context.Context, cfID, account, bucket string, keys []string) (int, error) {
	if !validBucket(bucket) || len(keys) == 0 || len(keys) > 1000 {
		return 0, ErrInvalid
	}
	ids := make([]types.ObjectIdentifier, 0, len(keys))
	for _, k := range keys {
		if !validKey(k) {
			return 0, ErrInvalid
		}
		ids = append(ids, types.ObjectIdentifier{Key: aws.String(k)})
	}
	c, err := s.client(ctx, cfID, account)
	if err != nil {
		return 0, err
	}
	out, err := c.DeleteObjects(ctx, &s3.DeleteObjectsInput{Bucket: &bucket, Delete: &types.Delete{Objects: ids, Quiet: aws.Bool(true)}})
	if err != nil {
		return 0, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	return len(keys) - len(out.Errors), nil
}

// Presign returns a time-limited URL (60 s to 7 days).
func (s *Service) Presign(ctx context.Context, cfID, account, bucket, key, method string, expires time.Duration) (string, error) {
	if !validBucket(bucket) || !validKey(key) || expires < time.Minute || expires > 7*24*time.Hour || (method != "GET" && method != "PUT") {
		return "", ErrInvalid
	}
	c, err := s.client(ctx, cfID, account)
	if err != nil {
		return "", err
	}
	ps := s3.NewPresignClient(c, func(o *s3.PresignOptions) { o.Expires = expires })
	if method == "PUT" {
		r, err := ps.PresignPutObject(ctx, &s3.PutObjectInput{Bucket: &bucket, Key: &key})
		if err != nil {
			return "", err
		}
		return r.URL, nil
	}
	r, err := ps.PresignGetObject(ctx, &s3.GetObjectInput{Bucket: &bucket, Key: &key})
	if err != nil {
		return "", err
	}
	return r.URL, nil
}

// ---- Multipart (resumable) ----

// Part is an uploaded part.
type Part struct {
	N    int32  `json:"n"`
	ETag string `json:"etag"`
	Size int64  `json:"size,omitempty"`
}

// MPUStart begins a multipart upload.
func (s *Service) MPUStart(ctx context.Context, cfID, account, bucket, key, contentType string) (string, error) {
	if !validBucket(bucket) || !validKey(key) {
		return "", ErrInvalid
	}
	c, err := s.client(ctx, cfID, account)
	if err != nil {
		return "", err
	}
	in := &s3.CreateMultipartUploadInput{Bucket: &bucket, Key: &key}
	if contentType != "" && len(contentType) < 128 {
		in.ContentType = &contentType
	}
	o, err := c.CreateMultipartUpload(ctx, in)
	if err != nil {
		return "", fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	return aws.ToString(o.UploadId), nil
}

// MPUPart uploads one part (1..10000, up to MaxPart bytes).
func (s *Service) MPUPart(ctx context.Context, cfID, account, bucket, key, uploadID string, n int32, body []byte) (string, error) {
	if !validBucket(bucket) || !validKey(key) || uploadID == "" || len(uploadID) > 512 || n < 1 || n > 10000 || len(body) == 0 || len(body) > MaxPart {
		return "", ErrInvalid
	}
	c, err := s.client(ctx, cfID, account)
	if err != nil {
		return "", err
	}
	o, err := c.UploadPart(ctx, &s3.UploadPartInput{Bucket: &bucket, Key: &key, UploadId: &uploadID, PartNumber: aws.Int32(n), Body: bytes.NewReader(body)})
	if err != nil {
		return "", fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	return strings.Trim(aws.ToString(o.ETag), `"`), nil
}

// MPUParts lists the parts already stored (resume).
func (s *Service) MPUParts(ctx context.Context, cfID, account, bucket, key, uploadID string) ([]Part, error) {
	if !validBucket(bucket) || !validKey(key) || uploadID == "" {
		return nil, ErrInvalid
	}
	c, err := s.client(ctx, cfID, account)
	if err != nil {
		return nil, err
	}
	var out []Part
	p := s3.NewListPartsPaginator(c, &s3.ListPartsInput{Bucket: &bucket, Key: &key, UploadId: &uploadID})
	for p.HasMorePages() {
		page, err := p.NextPage(ctx)
		if err != nil {
			return nil, fmt.Errorf("%w: %v", ErrUpstream, err)
		}
		for _, x := range page.Parts {
			out = append(out, Part{N: aws.ToInt32(x.PartNumber), ETag: strings.Trim(aws.ToString(x.ETag), `"`), Size: aws.ToInt64(x.Size)})
		}
	}
	if out == nil {
		out = []Part{}
	}
	return out, nil
}

// MPUComplete finishes the upload from the part list.
func (s *Service) MPUComplete(ctx context.Context, cfID, account, bucket, key, uploadID string, parts []Part) error {
	if !validBucket(bucket) || !validKey(key) || uploadID == "" || len(parts) == 0 || len(parts) > 10000 {
		return ErrInvalid
	}
	c, err := s.client(ctx, cfID, account)
	if err != nil {
		return err
	}
	sort.Slice(parts, func(i, j int) bool { return parts[i].N < parts[j].N })
	cp := make([]types.CompletedPart, len(parts))
	for i, p := range parts {
		cp[i] = types.CompletedPart{PartNumber: aws.Int32(p.N), ETag: aws.String(`"` + p.ETag + `"`)}
	}
	if _, err := c.CompleteMultipartUpload(ctx, &s3.CompleteMultipartUploadInput{Bucket: &bucket, Key: &key, UploadId: &uploadID, MultipartUpload: &types.CompletedMultipartUpload{Parts: cp}}); err != nil {
		return fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	return nil
}

// MPUAbort cancels an upload and frees its parts.
func (s *Service) MPUAbort(ctx context.Context, cfID, account, bucket, key, uploadID string) error {
	if !validBucket(bucket) || !validKey(key) || uploadID == "" {
		return ErrInvalid
	}
	c, err := s.client(ctx, cfID, account)
	if err != nil {
		return err
	}
	_, err = c.AbortMultipartUpload(ctx, &s3.AbortMultipartUploadInput{Bucket: &bucket, Key: &key, UploadId: &uploadID})
	return err
}

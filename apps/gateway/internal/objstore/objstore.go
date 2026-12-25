// Package objstore abstracts the S3-compatible object store (Cloudflare R2) used for encrypted backups.
package objstore

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"github.com/aws/aws-sdk-go-v2/feature/s3/transfermanager"
	"io"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/aws/aws-sdk-go-v2/service/s3/types"
	"github.com/aws/smithy-go"
)

// ErrNotFound is returned when an object does not exist.
var ErrNotFound = errors.New("objstore: not found")

// MaxObjectBytes bounds reads (a vault bundle is far smaller).
const MaxObjectBytes = 64 << 20

// Object describes a stored object.
type Object struct {
	Key      string
	Size     int64
	Modified time.Time
}

// Store is the minimal object API the gateway needs.
type Store interface {
	Put(ctx context.Context, key string, data []byte) error
	Get(ctx context.Context, key string) ([]byte, error)
	List(ctx context.Context, prefix string) ([]Object, error)
	Delete(ctx context.Context, key string) error
	// GetRange returns the first n bytes of an object (header validation without a full download).
	GetRange(ctx context.Context, key string, n int64) ([]byte, error)
	// GetStream opens an object from offset; PutStream uploads without holding it in memory (multipart for S3).
	GetStream(ctx context.Context, key string, offset int64) (io.ReadCloser, int64, error)
	PutStream(ctx context.Context, key string, r io.Reader) error
}

// Config selects an S3-compatible endpoint.
type Config struct {
	Endpoint        string
	Bucket          string
	AccessKeyID     string
	SecretAccessKey string
}

// S3 is the R2 implementation.
type S3 struct {
	c      *s3.Client
	bucket string
}

// NewS3 returns an R2/S3 store. client must be the egress-restricted HTTP client.
func NewS3(cfg Config, client *http.Client) *S3 {
	c := s3.New(s3.Options{
		BaseEndpoint: aws.String(cfg.Endpoint),
		Region:       "auto",
		Credentials:  credentials.NewStaticCredentialsProvider(cfg.AccessKeyID, cfg.SecretAccessKey, ""),
		UsePathStyle: true,
		HTTPClient:   client,
		// R2 does not accept the SDK's default CRC trailers; compute checksums only when required.
		RequestChecksumCalculation: aws.RequestChecksumCalculationWhenRequired,
		ResponseChecksumValidation: aws.ResponseChecksumValidationWhenRequired,
		RetryMaxAttempts:           3,
	})
	return &S3{c: c, bucket: cfg.Bucket}
}

func (s *S3) Put(ctx context.Context, key string, data []byte) error {
	_, err := s.c.PutObject(ctx, &s3.PutObjectInput{
		Bucket: &s.bucket, Key: &key, Body: bytes.NewReader(data), ContentType: aws.String("application/octet-stream"),
	})
	if err != nil {
		return fmt.Errorf("objstore: put %s: %w", key, err)
	}
	return nil
}

func (s *S3) Get(ctx context.Context, key string) ([]byte, error) {
	out, err := s.c.GetObject(ctx, &s3.GetObjectInput{Bucket: &s.bucket, Key: &key})
	if err != nil {
		var nf *types.NoSuchKey
		var ae smithy.APIError
		if errors.As(err, &nf) || (errors.As(err, &ae) && (ae.ErrorCode() == "NoSuchKey" || ae.ErrorCode() == "NotFound")) {
			return nil, ErrNotFound
		}
		return nil, fmt.Errorf("objstore: get %s: %w", key, err)
	}
	defer func() { _ = out.Body.Close() }()
	data, err := io.ReadAll(io.LimitReader(out.Body, MaxObjectBytes+1))
	if err != nil {
		return nil, err
	}
	if len(data) > MaxObjectBytes {
		return nil, errors.New("objstore: object too large")
	}
	return data, nil
}

func (s *S3) List(ctx context.Context, prefix string) ([]Object, error) {
	var objs []Object
	p := s3.NewListObjectsV2Paginator(s.c, &s3.ListObjectsV2Input{Bucket: &s.bucket, Prefix: &prefix})
	for p.HasMorePages() {
		page, err := p.NextPage(ctx)
		if err != nil {
			return nil, fmt.Errorf("objstore: list %s: %w", prefix, err)
		}
		for _, o := range page.Contents {
			obj := Object{Key: aws.ToString(o.Key), Size: aws.ToInt64(o.Size)}
			if o.LastModified != nil {
				obj.Modified = *o.LastModified
			}
			objs = append(objs, obj)
		}
	}
	sort.Slice(objs, func(i, j int) bool { return objs[i].Key < objs[j].Key })
	return objs, nil
}

// Memory is an in-memory Store for tests and unconfigured environments.
type Memory struct {
	mu   sync.Mutex
	data map[string][]byte
	mod  map[string]time.Time
	// FailPut makes Put fail (tests).
	FailPut bool
}

// NewMemory returns an empty in-memory store.
func NewMemory() *Memory { return &Memory{data: map[string][]byte{}, mod: map[string]time.Time{}} }

func (m *Memory) Put(_ context.Context, key string, data []byte) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.FailPut {
		return errors.New("memory: put failed")
	}
	m.data[key] = bytes.Clone(data)
	m.mod[key] = time.Now()
	return nil
}

func (m *Memory) Get(_ context.Context, key string) ([]byte, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	d, ok := m.data[key]
	if !ok {
		return nil, ErrNotFound
	}
	return bytes.Clone(d), nil
}

func (m *Memory) List(_ context.Context, prefix string) ([]Object, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	var out []Object
	for k, d := range m.data {
		if strings.HasPrefix(k, prefix) {
			out = append(out, Object{Key: k, Size: int64(len(d)), Modified: m.mod[k]})
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Key < out[j].Key })
	return out, nil
}

// Delete removes an object (missing keys are not an error).
func (s *S3) Delete(ctx context.Context, key string) error {
	if _, err := s.c.DeleteObject(ctx, &s3.DeleteObjectInput{Bucket: &s.bucket, Key: &key}); err != nil {
		return fmt.Errorf("objstore: delete %s: %w", key, err)
	}
	return nil
}

// Delete removes an object.
func (m *Memory) Delete(_ context.Context, key string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	delete(m.data, key)
	delete(m.mod, key)
	return nil
}

// GetRange returns up to the first n bytes of the object.
func (s *S3) GetRange(ctx context.Context, key string, n int64) ([]byte, error) {
	rng := fmt.Sprintf("bytes=0-%d", n-1)
	out, err := s.c.GetObject(ctx, &s3.GetObjectInput{Bucket: &s.bucket, Key: &key, Range: &rng})
	if err != nil {
		return nil, fmt.Errorf("objstore: range %s: %w", key, err)
	}
	defer func() { _ = out.Body.Close() }()
	return io.ReadAll(io.LimitReader(out.Body, n))
}

// GetRange returns up to the first n bytes of the object.
func (m *Memory) GetRange(_ context.Context, key string, n int64) ([]byte, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	d, ok := m.data[key]
	if !ok {
		return nil, ErrNotFound
	}
	return bytes.Clone(d[:min(int64(len(d)), n)]), nil
}

// SetModified lets tests control object ages.
func (m *Memory) SetModified(key string, t time.Time) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.mod[key] = t
}

// GetStream opens an object from offset and reports its total size.
func (s *S3) GetStream(ctx context.Context, key string, offset int64) (io.ReadCloser, int64, error) {
	in := &s3.GetObjectInput{Bucket: &s.bucket, Key: &key}
	if offset > 0 {
		rng := fmt.Sprintf("bytes=%d-", offset)
		in.Range = &rng
	}
	out, err := s.c.GetObject(ctx, in)
	if err != nil {
		return nil, 0, fmt.Errorf("objstore: stream %s: %w", key, err)
	}
	total := aws.ToInt64(out.ContentLength) + offset
	return out.Body, total, nil
}

// PutStream uploads r with multipart parts (16 MiB), so multi-gigabyte files never sit in memory.
func (s *S3) PutStream(ctx context.Context, key string, r io.Reader) error {
	tm := transfermanager.New(s.c, func(o *transfermanager.Options) { o.PartSizeBytes = 16 << 20 })
	if _, err := tm.UploadObject(ctx, &transfermanager.UploadObjectInput{Bucket: &s.bucket, Key: &key, Body: r}); err != nil {
		return fmt.Errorf("objstore: upload %s: %w", key, err)
	}
	return nil
}

// GetStream opens an object from offset.
func (m *Memory) GetStream(_ context.Context, key string, offset int64) (io.ReadCloser, int64, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	d, ok := m.data[key]
	if !ok {
		return nil, 0, ErrNotFound
	}
	return io.NopCloser(bytes.NewReader(bytes.Clone(d[min(offset, int64(len(d))):]))), int64(len(d)), nil
}

// PutStream stores everything read from r.
func (m *Memory) PutStream(ctx context.Context, key string, r io.Reader) error {
	b, err := io.ReadAll(r)
	if err != nil {
		return err
	}
	return m.Put(ctx, key, b)
}

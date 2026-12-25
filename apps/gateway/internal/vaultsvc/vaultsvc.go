// Package vaultsvc serves the encrypted vault bundle (Drive appData is the source of truth) and keeps
// encrypted copies in R2. The gateway only ever handles ciphertext (blueprint §2.2, §3.1, §3.4).
package vaultsvc

import (
	"bytes"
	"context"
	"database/sql"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/drive"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

// Errors surfaced to handlers.
var (
	ErrNotLinked = errors.New("vaultsvc: google account is not linked")
	ErrReconnect = errors.New("vaultsvc: google authorization must be renewed")
	ErrNotFound  = errors.New("vaultsvc: no vault yet")
	ErrConflict  = errors.New("vaultsvc: stale version")
	ErrPrecond   = errors.New("vaultsvc: If-Match or If-None-Match is required")
	ErrInvalid   = errors.New("vaultsvc: not a vault bundle")
	ErrNoBackup  = errors.New("vaultsvc: backup storage is not configured")
	ErrBadKey    = errors.New("vaultsvc: invalid backup key")
)

// DriveSource builds a Drive client for the linked Google account.
type DriveSource interface {
	Drive(ctx context.Context) (drive.Client, error) // ErrNotLinked if absent
	MarkRevoked(ctx context.Context)                 // called when Google rejects the grant
}

// WIB is the owner's time zone (fixed offset: the distroless image has no tzdata).
var WIB = time.FixedZone("WIB", 7*3600)

const (
	lastBackupAtKV      = "vault_last_backup_at"
	lastBackupVersionKV = "vault_last_backup_version"
	backupPrefix        = "vault/"
)

var backupKeyRe = regexp.MustCompile(`^[0-9]{4}-[0-9]{2}(-[0-9]{2})?$`)

// Backup describes one object in R2.
type Backup struct {
	Key       string
	CreatedAt time.Time
	SizeBytes int64
}

// Service is the vault bundle service.
type Service struct {
	src DriveSource
	r2  objstore.Store // nil when R2 is not configured
	st  *store.Store
	now func() time.Time

	mu sync.Mutex // serialises writes so If-Match is atomic within this gateway
}

// New returns a Service. r2 may be nil.
func New(src DriveSource, r2 objstore.Store, st *store.Store) *Service {
	return &Service{src: src, r2: r2, st: st, now: time.Now}
}

func (s *Service) client(ctx context.Context) (drive.Client, error) {
	c, err := s.src.Drive(ctx)
	if err != nil {
		return nil, err
	}
	return c, nil
}

func (s *Service) mapDriveErr(ctx context.Context, err error) error {
	if errors.Is(err, drive.ErrUnauthorized) {
		s.src.MarkRevoked(ctx)
		return ErrReconnect
	}
	return err
}

// Initialized reports whether a vault bundle exists (false if Google is not linked).
func (s *Service) Initialized(ctx context.Context) bool {
	c, err := s.client(ctx)
	if err != nil {
		return false
	}
	_, err = c.Find(ctx)
	return err == nil
}

// Get returns the ciphertext and its ETag.
func (s *Service) Get(ctx context.Context) ([]byte, string, error) {
	c, err := s.client(ctx)
	if err != nil {
		return nil, "", err
	}
	f, err := c.Find(ctx)
	if errors.Is(err, drive.ErrNotFound) {
		return nil, "", ErrNotFound
	}
	if err != nil {
		return nil, "", s.mapDriveErr(ctx, err)
	}
	data, err := c.Download(ctx, f.ID)
	if err != nil {
		return nil, "", s.mapDriveErr(ctx, err)
	}
	return data, f.ETag(), nil
}

// Put stores a new bundle. Exactly one of ifMatch (update) or ifNoneMatch (first write) must be set.
func (s *Service) Put(ctx context.Context, data []byte, ifMatch string, ifNoneMatch bool) (string, error) {
	if !looksLikeBundle(data) {
		return "", ErrInvalid
	}
	if ifMatch == "" && !ifNoneMatch {
		return "", ErrPrecond
	}
	c, err := s.client(ctx)
	if err != nil {
		return "", err
	}
	s.mu.Lock()
	defer s.mu.Unlock()

	f, err := c.Find(ctx)
	switch {
	case errors.Is(err, drive.ErrNotFound):
		if ifMatch != "" {
			return "", ErrConflict // client expects an existing version that is gone
		}
		nf, err := c.Create(ctx, data)
		if err != nil {
			return "", s.mapDriveErr(ctx, err)
		}
		return nf.ETag(), nil
	case err != nil:
		return "", s.mapDriveErr(ctx, err)
	}
	if ifNoneMatch || ifMatch != f.ETag() {
		return "", ErrConflict
	}
	uf, err := c.Update(ctx, f.ID, data)
	if err != nil {
		return "", s.mapDriveErr(ctx, err)
	}
	return uf.ETag(), nil
}

// looksLikeBundle is a cheap sanity check (magic + version + size); the server cannot and does not verify content.
func looksLikeBundle(b []byte) bool {
	return len(b) >= 9 && len(b) <= drive.MaxBundleBytes && bytes.Equal(b[:4], []byte("NYXV")) && b[4] == 1
}

// DailyKey and MonthlyKey name backup objects by WIB date.
func DailyKey(t time.Time) string   { return t.In(WIB).Format("2006-01-02") }
func MonthlyKey(t time.Time) string { return t.In(WIB).Format("2006-01") }

// Backup copies the current Drive ciphertext to R2 as the daily object (and the monthly object when it
// does not exist yet). Unless force is set it is a no-op when nothing changed since the last backup.
func (s *Service) Backup(ctx context.Context, force bool) (Backup, bool, error) {
	if s.r2 == nil {
		return Backup{}, false, ErrNoBackup
	}
	c, err := s.client(ctx)
	if err != nil {
		return Backup{}, false, err
	}
	f, err := c.Find(ctx)
	if errors.Is(err, drive.ErrNotFound) {
		return Backup{}, false, ErrNotFound
	}
	if err != nil {
		return Backup{}, false, s.mapDriveErr(ctx, err)
	}
	now := s.now()
	daily := DailyKey(now)
	if !force && s.lastBackedUpVersion(ctx) == f.Version {
		if objs, err := s.r2.List(ctx, backupPrefix+daily); err == nil && len(objs) > 0 {
			return Backup{Key: daily, CreatedAt: objs[0].Modified, SizeBytes: objs[0].Size}, false, nil
		}
	}
	data, err := c.Download(ctx, f.ID)
	if err != nil {
		return Backup{}, false, s.mapDriveErr(ctx, err)
	}
	if !looksLikeBundle(data) {
		return Backup{}, false, ErrInvalid
	}
	if err := s.r2.Put(ctx, backupPrefix+daily+".enc", data); err != nil {
		return Backup{}, false, fmt.Errorf("vaultsvc: r2 backup: %w", err)
	}
	monthly := MonthlyKey(now)
	if objs, err := s.r2.List(ctx, backupPrefix+monthly+".enc"); err == nil && len(objs) == 0 {
		if err := s.r2.Put(ctx, backupPrefix+monthly+".enc", data); err != nil {
			return Backup{}, false, fmt.Errorf("vaultsvc: r2 monthly backup: %w", err)
		}
	}
	_ = s.st.SetKV(ctx, db.SetKVParams{Key: lastBackupVersionKV, Value: []byte(strconv.FormatInt(f.Version, 10)), UpdatedAt: now.Unix()})
	_ = s.st.SetKV(ctx, db.SetKVParams{Key: lastBackupAtKV, Value: []byte(strconv.FormatInt(now.Unix(), 10)), UpdatedAt: now.Unix()})
	return Backup{Key: daily, CreatedAt: now, SizeBytes: int64(len(data))}, true, nil
}

func (s *Service) lastBackedUpVersion(ctx context.Context) int64 {
	v, err := s.st.GetKV(ctx, lastBackupVersionKV)
	if err != nil {
		if !errors.Is(err, sql.ErrNoRows) {
			return -1
		}
		return -1
	}
	n, err := strconv.ParseInt(string(v), 10, 64)
	if err != nil {
		return -1
	}
	return n
}

// ListBackups returns the backups in R2, newest first.
func (s *Service) ListBackups(ctx context.Context) ([]Backup, error) {
	if s.r2 == nil {
		return nil, ErrNoBackup
	}
	objs, err := s.r2.List(ctx, backupPrefix)
	if err != nil {
		return nil, err
	}
	out := make([]Backup, 0, len(objs))
	for i := len(objs) - 1; i >= 0; i-- {
		o := objs[i]
		key := o.Key[len(backupPrefix):]
		if len(key) > 4 && key[len(key)-4:] == ".enc" {
			key = key[:len(key)-4]
		}
		if backupKeyRe.MatchString(key) {
			out = append(out, Backup{Key: key, CreatedAt: o.Modified, SizeBytes: o.Size})
		}
	}
	return out, nil
}

// GetBackup returns one backup's ciphertext (for restore).
func (s *Service) GetBackup(ctx context.Context, key string) ([]byte, error) {
	if s.r2 == nil {
		return nil, ErrNoBackup
	}
	if !backupKeyRe.MatchString(key) {
		return nil, ErrBadKey
	}
	data, err := s.r2.Get(ctx, backupPrefix+key+".enc")
	if errors.Is(err, objstore.ErrNotFound) {
		return nil, ErrNotFound
	}
	return data, err
}

// LastBackupAt returns when the last R2 backup completed (zero if never).
func (s *Service) LastBackupAt(ctx context.Context) time.Time {
	v, err := s.st.GetKV(ctx, lastBackupAtKV)
	if err != nil {
		return time.Time{}
	}
	n, err := strconv.ParseInt(string(v), 10, 64)
	if err != nil {
		return time.Time{}
	}
	return time.Unix(n, 0)
}

// R2Configured reports whether backups can be written.
func (s *Service) R2Configured() bool { return s.r2 != nil }

// R2Ping lists the backup prefix to prove R2 is reachable with the configured credentials.
func (s *Service) R2Ping(ctx context.Context) error {
	if s.r2 == nil {
		return ErrNoBackup
	}
	_, err := s.r2.List(ctx, backupPrefix)
	return err
}

// DriveReachable reports whether the linked Drive can be queried.
func (s *Service) DriveReachable(ctx context.Context) error {
	c, err := s.client(ctx)
	if err != nil {
		return err
	}
	if _, err := c.Find(ctx); err != nil && !errors.Is(err, drive.ErrNotFound) {
		return s.mapDriveErr(ctx, err)
	}
	return nil
}

// MaxAttachmentBytes bounds one encrypted attachment (10 MiB of data plus the AEAD overhead; VLT-06).
const MaxAttachmentBytes = 10<<20 + 1024

// ErrAttachmentTooLarge is returned for oversized attachments.
var ErrAttachmentTooLarge = errors.New("vaultsvc: attachment too large")

var attachmentID = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

func attachmentName(id string) (string, error) {
	if !attachmentID.MatchString(id) {
		return "", ErrInvalid
	}
	return "attachments/" + id + ".enc", nil
}

// PutAttachment stores an already-encrypted attachment as its own appData file. The server never sees plaintext.
func (s *Service) PutAttachment(ctx context.Context, id string, data []byte) error {
	name, err := attachmentName(id)
	if err != nil {
		return err
	}
	if len(data) == 0 || len(data) > MaxAttachmentBytes {
		return ErrAttachmentTooLarge
	}
	c, err := s.client(ctx)
	if err != nil {
		return err
	}
	f, err := c.FindNamed(ctx, name)
	switch {
	case errors.Is(err, drive.ErrNotFound):
		_, err = c.CreateNamed(ctx, name, data)
	case err != nil:
	default:
		_, err = c.Update(ctx, f.ID, data)
	}
	return s.mapDriveErr(ctx, err)
}

// GetAttachment returns the ciphertext.
func (s *Service) GetAttachment(ctx context.Context, id string) ([]byte, error) {
	name, err := attachmentName(id)
	if err != nil {
		return nil, err
	}
	c, err := s.client(ctx)
	if err != nil {
		return nil, err
	}
	f, err := c.FindNamed(ctx, name)
	if err != nil {
		return nil, s.mapDriveErr(ctx, err)
	}
	b, err := c.Download(ctx, f.ID)
	return b, s.mapDriveErr(ctx, err)
}

// DeleteAttachment removes it (missing is fine).
func (s *Service) DeleteAttachment(ctx context.Context, id string) error {
	name, err := attachmentName(id)
	if err != nil {
		return err
	}
	c, err := s.client(ctx)
	if err != nil {
		return err
	}
	f, err := c.FindNamed(ctx, name)
	if errors.Is(err, drive.ErrNotFound) {
		return nil
	}
	if err != nil {
		return s.mapDriveErr(ctx, err)
	}
	return s.mapDriveErr(ctx, c.Delete(ctx, f.ID))
}

// ListAttachments returns the ids of stored attachments (for orphan clean-up, VLT-06).
func (s *Service) ListAttachments(ctx context.Context) ([]string, error) {
	c, err := s.client(ctx)
	if err != nil {
		return nil, err
	}
	names, err := c.ListNamed(ctx, "attachments/")
	if err != nil {
		return nil, s.mapDriveErr(ctx, err)
	}
	ids := make([]string, 0, len(names))
	for _, n := range names {
		id := strings.TrimSuffix(strings.TrimPrefix(n, "attachments/"), ".enc")
		if attachmentID.MatchString(id) {
			ids = append(ids, id)
		}
	}
	return ids, nil
}

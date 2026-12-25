// Package drive wraps the Google Drive v3 API for the single file this app keeps in the owner's
// `appDataFolder`: the encrypted vault bundle (blueprint §3.1). With the `drive.appdata` scope the
// gateway can only see files the app itself created there.
package drive

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strconv"
	"strings"

	gdrive "google.golang.org/api/drive/v3"
	"google.golang.org/api/googleapi"
	"google.golang.org/api/option"
)

// VaultFileName is the bundle's file name inside appDataFolder.
const VaultFileName = "vault.v1.enc"

// MaxBundleBytes bounds uploads and downloads (a bundle is normally well below 1 MiB).
const MaxBundleBytes = 16 << 20

// ErrNotFound is returned when the file does not exist yet.
var ErrNotFound = errors.New("drive: vault file not found")

// File identifies the stored bundle. Version increases on every content change and is the basis of the ETag.
type File struct {
	ID      string
	Version int64
	Size    int64
}

// ETag returns the strong entity tag used for If-Match.
func (f File) ETag() string { return `"` + strconv.FormatInt(f.Version, 10) + `"` }

// Client is what the gateway needs from Drive: the vault bundle plus other app-owned files
// (audit logs). All files live in appDataFolder, so the gateway cannot see anything else in Drive.
type Client interface {
	Find(ctx context.Context) (*File, error)
	Download(ctx context.Context, id string) ([]byte, error)
	Create(ctx context.Context, data []byte) (*File, error)
	Update(ctx context.Context, id string, data []byte) (*File, error)
	FindNamed(ctx context.Context, name string) (*File, error)
	CreateNamed(ctx context.Context, name string, data []byte) (*File, error)
	Delete(ctx context.Context, id string) error
	// ListNamed returns the names of appData files that start with prefix (e.g. "attachments/").
	ListNamed(ctx context.Context, prefix string) ([]string, error)
}

// API is the real Drive implementation.
type API struct{ svc *gdrive.Service }

// New builds a Client from an OAuth2-authorised HTTP client. endpoint overrides the API root (tests).
func New(ctx context.Context, hc *http.Client, endpoint string) (*API, error) {
	opts := []option.ClientOption{option.WithHTTPClient(hc)}
	if endpoint != "" {
		opts = append(opts, option.WithEndpoint(endpoint))
	}
	svc, err := gdrive.NewService(ctx, opts...)
	if err != nil {
		return nil, err
	}
	return &API{svc: svc}, nil
}

func fromAPI(f *gdrive.File) *File { return &File{ID: f.Id, Version: f.Version, Size: f.Size} }

func (a *API) Find(ctx context.Context) (*File, error) { return a.FindNamed(ctx, VaultFileName) }

// namePattern limits file names to a safe set before they are interpolated into a Drive query.
var namePattern = regexp.MustCompile(`^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$`)

func validName(n string) bool { return namePattern.MatchString(n) && !strings.Contains(n, "..") }

// FindNamed finds an app-owned file by exact name in appDataFolder (nil error + ErrNotFound if absent).
func (a *API) FindNamed(ctx context.Context, name string) (*File, error) {
	if !validName(name) {
		return nil, errors.New("drive: invalid file name")
	}
	res, err := a.svc.Files.List().Context(ctx).
		Spaces("appDataFolder").
		Q(fmt.Sprintf("name = '%s' and trashed = false", name)).
		Fields("files(id,version,size)").PageSize(2).Do()
	if err != nil {
		return nil, wrap(err)
	}
	switch len(res.Files) {
	case 0:
		return nil, ErrNotFound
	case 1:
		return fromAPI(res.Files[0]), nil
	default:
		return nil, errors.New("drive: more than one vault file in appDataFolder") // never guess which one is right
	}
}

func (a *API) ListNamed(ctx context.Context, prefix string) ([]string, error) {
	if !validName(prefix + "x") {
		return nil, errors.New("drive: invalid prefix")
	}
	var out []string
	tok := ""
	for page := 0; page < 50; page++ {
		call := a.svc.Files.List().Context(ctx).Spaces("appDataFolder").
			Q(fmt.Sprintf("name contains '%s' and trashed = false", prefix)).Fields("nextPageToken,files(name)").PageSize(200)
		if tok != "" {
			call = call.PageToken(tok)
		}
		res, err := call.Do()
		if err != nil {
			return nil, wrap(err)
		}
		for _, f := range res.Files {
			if strings.HasPrefix(f.Name, prefix) {
				out = append(out, f.Name)
			}
		}
		if tok = res.NextPageToken; tok == "" {
			break
		}
	}
	return out, nil
}

func (a *API) Download(ctx context.Context, id string) ([]byte, error) {
	resp, err := a.svc.Files.Get(id).Context(ctx).Download()
	if err != nil {
		return nil, wrap(err)
	}
	defer func() { _ = resp.Body.Close() }()
	data, err := io.ReadAll(io.LimitReader(resp.Body, MaxBundleBytes+1))
	if err != nil {
		return nil, err
	}
	if len(data) > MaxBundleBytes {
		return nil, errors.New("drive: bundle too large")
	}
	return data, nil
}

func (a *API) Create(ctx context.Context, data []byte) (*File, error) {
	return a.CreateNamed(ctx, VaultFileName, data)
}

// CreateNamed creates an app-owned file in appDataFolder.
func (a *API) CreateNamed(ctx context.Context, name string, data []byte) (*File, error) {
	if !validName(name) {
		return nil, errors.New("drive: invalid file name")
	}
	f, err := a.svc.Files.Create(&gdrive.File{Name: name, Parents: []string{"appDataFolder"}}).Context(ctx).
		Media(bytes.NewReader(data), googleapi.ContentType("application/octet-stream")).Fields("id,version,size").Do()
	if err != nil {
		return nil, wrap(err)
	}
	return fromAPI(f), nil
}

func (a *API) Update(ctx context.Context, id string, data []byte) (*File, error) {
	f, err := a.svc.Files.Update(id, &gdrive.File{}).Context(ctx).
		Media(bytes.NewReader(data), googleapi.ContentType("application/octet-stream")).Fields("id,version,size").Do()
	if err != nil {
		return nil, wrap(err)
	}
	return fromAPI(f), nil
}

// Delete removes an app-owned file.
func (a *API) Delete(ctx context.Context, id string) error {
	if err := a.svc.Files.Delete(id).Context(ctx).Do(); err != nil {
		return wrap(err)
	}
	return nil
}

// ErrUnauthorized signals a revoked/expired grant (the user must reconnect Google).
var ErrUnauthorized = errors.New("drive: google authorization is no longer valid")

func wrap(err error) error {
	var ge *googleapi.Error
	if errors.As(err, &ge) && (ge.Code == http.StatusUnauthorized || ge.Code == http.StatusForbidden && len(ge.Errors) > 0 && ge.Errors[0].Reason == "authError") {
		return ErrUnauthorized
	}
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return err
	}
	// oauth2 invalid_grant surfaces as a *url.Error / oauth2.RetrieveError from the token source.
	if isInvalidGrant(err) {
		return ErrUnauthorized
	}
	return fmt.Errorf("drive: %w", err)
}

package server

import (
	"database/sql"
	"errors"
	"net/http"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/engines"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

type backupInfo struct {
	FinishedAt time.Time `json:"finishedAt"`
	Bytes      int64     `json:"bytes"`
}

// systemHealth is the health page of the admin. Values nobody reported are null.
type systemHealth struct {
	Version  string `json:"version"`
	Build    string `json:"build"`
	Database struct {
		Bytes int64 `json:"bytes"`
	} `json:"database"`
	// SupervisorReporting is false when the engine container has been silent for some seconds.
	SupervisorReporting bool              `json:"supervisorReporting"`
	MemoryAvailable     *int64            `json:"memoryAvailableBytes"`
	MaxEngine           *int64            `json:"maxEngineBytes"`
	Engines             []engines.Running `json:"engines"`
	// Backup is null when no backup has been recorded.
	Backup *backupInfo `json:"backup"`
}

// SystemHealthHandler serves GET /v1/system/health.
func (f *Features) SystemHealthHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		out := systemHealth{Version: f.Status.Version, Build: f.Status.Build, Engines: []engines.Running{}}
		if err := f.St.DB.QueryRowContext(r.Context(), `SELECT pg_database_size(current_database())`).Scan(&out.Database.Bytes); err != nil {
			problem.Respond(f.Log)(w, r, err)
			return
		}
		var at int64
		var b backupInfo
		switch err := f.St.DB.QueryRowContext(r.Context(),
			`SELECT finished_at, bytes FROM backups ORDER BY finished_at DESC LIMIT 1`).Scan(&at, &b.Bytes); {
		case err == nil:
			b.FinishedAt = time.Unix(at, 0).UTC()
			out.Backup = &b
		case !errors.Is(err, sql.ErrNoRows):
			problem.Respond(f.Log)(w, r, err)
			return
		}
		if f.Engines != nil {
			list, rep, fresh, err := f.Engines.Overview(r.Context())
			if err != nil {
				problem.Respond(f.Log)(w, r, err)
				return
			}
			out.Engines, out.SupervisorReporting = list, fresh
			if fresh {
				out.MemoryAvailable = &rep.AvailableBytes
				if rep.MaxEngineBytes > 0 {
					out.MaxEngine = &rep.MaxEngineBytes
				}
			}
		}
		w.Header().Set("Cache-Control", "no-store")
		writeJSON(w, http.StatusOK, out)
	})
}

package integrations

import (
	"database/sql"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

func dbUpdate(id string, blob []byte) db.UpdateIntegrationTokenParams {
	return db.UpdateIntegrationTokenParams{TokenBlob: blob, Status: StatusOK, CheckedAt: sql.NullInt64{}, ID: id}
}

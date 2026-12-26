package server

import (
	"github.com/getkin/kin-openapi/openapi3"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
)

func apiSwagger() (*openapi3.T, error) { return api.GetSpec() }

package server

// Every operation in api/openapi.yaml is now implemented; the compiler enforces that Server satisfies
// api.StrictServerInterface, so a new operation cannot ship without a handler.

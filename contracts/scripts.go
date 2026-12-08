// Package contracts owns the atomic task state transitions shared by both services.
package contracts

import "embed"

//go:embed *.lua
var Scripts embed.FS

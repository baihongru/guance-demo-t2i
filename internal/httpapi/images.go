package httpapi

import (
	"image/png"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"t2i/internal/httpx"
	"time"

	"t2i/internal/tasks"
)

func (s *Server) upload(w http.ResponseWriter, r *http.Request) {
	if !httpx.Equal(r.Header.Get("Authorization"), "Bearer "+s.Config.WorkerToken) {
		httpx.Fail(w, 401, "unauthorized")
		return
	}
	id := r.PathValue("id")
	worker := r.Header.Get("X-Worker-ID")
	if !tasks.ValidID(id) || !tasks.ValidID(worker) {
		httpx.Fail(w, 400, "invalid identity")
		return
	}
	_ = http.NewResponseController(w).SetReadDeadline(time.Now().Add(2 * time.Minute))
	f, err := os.CreateTemp(filepath.Join(s.Files.Root, "staging"), "image-")
	if err != nil {
		httpx.Fail(w, 500, "storage unavailable")
		return
	}
	defer os.Remove(f.Name())
	defer f.Close()
	if _, err = io.Copy(f, http.MaxBytesReader(w, r.Body, 8<<20)); err != nil {
		httpx.Fail(w, 413, "image too large or incomplete")
		return
	}
	if _, err = f.Seek(0, 0); err != nil {
		httpx.Fail(w, 500, "storage unavailable")
		return
	}
	image, err := png.DecodeConfig(f)
	if err != nil || image.Width != 256 || image.Height != 256 {
		httpx.Fail(w, 400, "expected a 256 x 256 PNG")
		return
	}
	if _, err = f.Seek(0, 0); err != nil {
		httpx.Fail(w, 500, "storage unavailable")
		return
	}
	if _, err = png.Decode(f); err != nil {
		httpx.Fail(w, 400, "invalid PNG data")
		return
	}
	if err = f.Close(); err != nil {
		httpx.Fail(w, 500, "storage unavailable")
		return
	}
	unlock := s.Files.Lock(id)
	defer unlock()
	t, err := s.Store.Get(r.Context(), id)
	if err != nil {
		httpx.Fail(w, 503, "task store unavailable")
		return
	}
	if t.Status != "running" || t.Worker != worker || t.LeaseUntil <= time.Now().UnixMilli() {
		httpx.Fail(w, 409, "task lease is no longer valid")
		return
	}
	if err = s.Files.Commit(id, f.Name()); err != nil {
		httpx.Fail(w, 500, "storage unavailable")
		return
	}
	ok, err := s.Store.CommitImage(r.Context(), id, worker)
	if err != nil {
		httpx.Fail(w, 503, "task store unavailable")
		return
	}
	if !ok {
		_ = s.Files.Remove(id)
		httpx.Fail(w, 409, "task lease is no longer valid")
		return
	}
	w.WriteHeader(204)
}
func (s *Server) image(w http.ResponseWriter, r *http.Request) {
	t, ok := s.task(w, r)
	if !ok {
		return
	}
	if t.ImageURL == "" {
		httpx.Fail(w, 404, "图片尚未生成")
		return
	}
	w.Header().Set("Content-Type", "image/png")
	w.Header().Set("Cache-Control", "private, no-store")
	http.ServeFile(w, r, s.Files.Path(t.ID))
}

package profiles

import (
	"context"
	"crypto/sha256"
	"embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
	"t2i/internal/httpx"
	"t2i/internal/tasks"
)

const (
	maxFile  = 24 << 20
	maxRaw   = 128 << 20
	expiring = "profiles:exporting"
	cleanup  = "profiles:cleanup"
)

//go:embed view.html view.js
var page embed.FS

type Server struct {
	Store                                     *tasks.Store
	Directory, WorkerToken, ReadToken, Assets string
	writes                                    chan struct{}
	locks                                     [64]sync.Mutex
}

func New(store *tasks.Store, directory, workerToken, readToken, assets string) (*Server, error) {
	if workerToken == "" || len(readToken) < 24 || workerToken == readToken {
		return nil, errors.New("profile credentials must be configured and distinct")
	}
	if err := os.MkdirAll(directory, 0750); err != nil {
		return nil, err
	}
	// Recreate deployment guarantees there is no live writer during startup.
	entries, err := os.ReadDir(directory)
	if err != nil {
		return nil, err
	}
	for _, entry := range entries {
		if strings.HasPrefix(entry.Name(), ".upload-") {
			if err = os.Remove(filepath.Join(directory, entry.Name())); err != nil {
				return nil, err
			}
		}
	}
	return &Server{Store: store, Directory: directory, WorkerToken: workerToken, ReadToken: readToken, Assets: assets, writes: make(chan struct{}, 2)}, nil
}

func (s *Server) Routes() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) })
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), time.Second)
		defer cancel()
		if s.Store.DB.Ping(ctx).Err() != nil {
			httpx.Fail(w, 503, "Profile index unavailable")
			return
		}
		w.WriteHeader(204)
	})
	mux.HandleFunc("PUT /internal/profiles/{id}", s.authorize(s.WorkerToken, s.upload))
	mux.HandleFunc("GET /profiles/view", s.view)
	mux.HandleFunc("GET /profiles/tasks/{id}/detail", s.authorize(s.ReadToken, s.detail))
	mux.HandleFunc("GET /profiles/tasks/{id}/file", s.authorize(s.ReadToken, s.download))
	mux.HandleFunc("GET /profiles/view.js", func(w http.ResponseWriter, r *http.Request) {
		s.servePage(w, r, "view.js", "text/javascript; charset=utf-8")
	})
	perfetto := http.StripPrefix("/profiles/perfetto/", http.FileServer(http.Dir(s.Assets)))
	mux.HandleFunc("GET /profiles/perfetto/", func(w http.ResponseWriter, r *http.Request) {
		cookie, err := r.Cookie("t2i_profile_assets")
		if err != nil || !httpx.Equal(s.ReadToken, cookie.Value) {
			httpx.Fail(w, 401, "Profile authorization required")
			return
		}
		// Keep the pinned UI self-contained, including its optional network probes.
		w.Header().Set("Content-Security-Policy", "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval' blob:; connect-src 'self' blob:; worker-src 'self' blob:")
		perfetto.ServeHTTP(w, r)
	})
	return httpx.Observe(mux, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("X-Frame-Options", "SAMEORIGIN")
		w.Header().Set("Referrer-Policy", "no-referrer")
		w.Header().Set("Cache-Control", "no-store")
		mux.ServeHTTP(w, r)
	}))
}

func (s *Server) servePage(w http.ResponseWriter, r *http.Request, name, contentType string) {
	body, err := page.ReadFile(name)
	if err != nil {
		httpx.Fail(w, 500, "Profile viewer unavailable")
		return
	}
	w.Header().Set("Content-Type", contentType)
	if r.Method != "HEAD" {
		_, _ = w.Write(body)
	}
}

func (s *Server) view(w http.ResponseWriter, r *http.Request) {
	query := r.URL.Query()
	if query.Has("token") {
		if !httpx.Equal(s.ReadToken, query.Get("token")) {
			httpx.Fail(w, 401, "请从原始 Profile 联动链接重新打开")
			return
		}
		s.setAssetCookie(w, r)
	}
	// The shell contains no task data. Reloads recover the Bearer in the browser.
	s.servePage(w, r, "view.html", "text/html; charset=utf-8")
}

func (s *Server) setAssetCookie(w http.ResponseWriter, r *http.Request) {
	http.SetCookie(w, &http.Cookie{Name: "t2i_profile_assets", Value: s.ReadToken,
		Path: "/profiles/perfetto/", HttpOnly: true, Secure: r.TLS != nil,
		SameSite: http.SameSiteStrictMode})
}

func (s *Server) authorize(token string, fn http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !httpx.Equal("Bearer "+token, r.Header.Get("Authorization")) {
			httpx.Fail(w, 401, "Profile authorization required")
			return
		}
		fn(w, r)
	}
}

func (s *Server) task(w http.ResponseWriter, r *http.Request, id string) (tasks.Task, bool) {
	if !tasks.ValidID(id) {
		httpx.Fail(w, 404, "Profile not found")
		return tasks.Task{}, false
	}
	task, err := s.Store.Get(r.Context(), id)
	if errors.Is(err, redis.Nil) || (err == nil && (task.Status == "deleting" || task.Profile == "")) {
		httpx.Fail(w, 404, "Profile not found")
		return tasks.Task{}, false
	}
	if err != nil {
		httpx.Fail(w, 503, "Profile index unavailable")
		return tasks.Task{}, false
	}
	return task, true
}

func (s *Server) detail(w http.ResponseWriter, r *http.Request) {
	if task, ok := s.task(w, r, r.PathValue("id")); ok {
		if task.Profile == "ready" {
			// A restored history entry can outlive the asset session cookie.
			s.setAssetCookie(w, r)
		}
		httpx.JSON(w, 200, struct {
			Status   string          `json:"profile_status"`
			Error    string          `json:"profile_error,omitempty"`
			Metadata json.RawMessage `json:"profile_metadata,omitempty"`
		}{task.Profile, task.ProfileError, task.ProfileMetadata})
	}
}

func (s *Server) file(id string) string {
	return filepath.Join(s.Directory, id+".json.gz")
}

func (s *Server) lock(id string) func() {
	key, _ := hex.DecodeString(id[:2])
	mutex := &s.locks[int(key[0])%len(s.locks)]
	mutex.Lock()
	return mutex.Unlock
}

func (s *Server) download(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	if !tasks.ValidID(id) {
		httpx.Fail(w, 404, "Profile not found")
		return
	}
	unlock := s.lock(id)
	task, ok := s.task(w, r, id)
	if !ok || task.Profile != "ready" {
		unlock()
		if ok {
			httpx.Fail(w, 409, "Profile file is not ready")
		}
		return
	}
	file, err := os.Open(s.file(id))
	unlock()
	if err != nil {
		httpx.Fail(w, 503, "Profile file unavailable")
		return
	}
	defer file.Close()
	stat, err := file.Stat()
	if err != nil {
		httpx.Fail(w, 503, "Profile file unavailable")
		return
	}
	w.Header().Set("Content-Type", "application/gzip")
	w.Header().Set("Content-Disposition", "attachment; filename="+id+".json.gz")
	http.ServeContent(w, r, "", stat.ModTime(), file)
}

func (s *Server) transition(ctx context.Context, id, worker, group, operation, data, digest string) (int, error) {
	return tasks.Script("profile").Run(ctx, s.Store.DB, []string{"task:" + id, expiring},
		id, worker, group, operation, time.Now().UnixMilli(), data, digest).Int()
}

func stageUpload(w http.ResponseWriter, r *http.Request, tmp *os.File, hash io.Writer) bool {
	if _, err := io.Copy(io.MultiWriter(tmp, hash), http.MaxBytesReader(w, r.Body, maxFile)); err != nil {
		var disk *os.PathError
		if (errors.As(err, &disk) && disk.Op == "write" && disk.Path == tmp.Name()) || errors.Is(err, io.ErrShortWrite) {
			httpx.Fail(w, 503, "Profile storage unavailable")
		} else {
			httpx.Fail(w, 400, "Profile body could not be staged")
		}
		return false
	}
	return true
}

func (s *Server) upload(w http.ResponseWriter, r *http.Request) {
	id, worker := r.PathValue("id"), r.Header.Get("X-Worker-ID")
	if !tasks.ValidID(id) || worker == "" || r.ContentLength <= 0 || r.ContentLength > maxFile {
		httpx.Fail(w, 400, "invalid Profile upload")
		return
	}
	task, ok := s.task(w, r, id)
	if !ok {
		return
	}
	if task.Worker != worker {
		httpx.Fail(w, 403, "Profile execution ownership invalid")
		return
	}
	select {
	case s.writes <- struct{}{}:
		defer func() { <-s.writes }()
	default:
		httpx.Fail(w, 429, "Profile upload capacity reached")
		return
	}
	tmp, err := os.CreateTemp(s.Directory, ".upload-")
	if err != nil {
		httpx.Fail(w, 503, "Profile storage unavailable")
		return
	}
	defer os.Remove(tmp.Name())
	defer tmp.Close()
	hasher := sha256.New()
	if !stageUpload(w, r, tmp, hasher) {
		return
	}
	if _, err = tmp.Seek(0, io.SeekStart); err != nil {
		httpx.Fail(w, 503, "Profile staging unavailable")
		return
	}
	metadata, raw, err := inspect(tmp)
	if err != nil {
		httpx.Fail(w, 422, "Profile trace is invalid or exceeds its limits")
		return
	}
	if metadata.TaskID != id || metadata.Worker != worker || metadata.Group != task.Group || metadata.Instance == "" || metadata.Steps < 1 || metadata.Steps > 100 {
		httpx.Fail(w, 422, "Profile metadata does not match the execution")
		return
	}
	digest := hex.EncodeToString(hasher.Sum(nil))
	unlock := s.lock(id)
	defer unlock()
	code, err := s.transition(r.Context(), id, worker, task.Group, "check", "", digest)
	if err != nil {
		httpx.Fail(w, 503, "Profile index unavailable")
		return
	}
	if code == 208 {
		w.WriteHeader(204)
		return
	}
	if code != 204 {
		httpx.Fail(w, code, "Profile upload rejected")
		return
	}
	if err = tmp.Sync(); err == nil {
		err = tmp.Close()
	}
	if err == nil {
		err = os.Rename(tmp.Name(), s.file(id))
	}
	if err != nil {
		httpx.Fail(w, 503, "Profile storage unavailable")
		return
	}
	code, err = s.transition(r.Context(), id, worker, task.Group, "commit", string(raw), digest)
	if err != nil {
		// A lost Redis response can mean the write committed. Deletion or an
		// identical retry will reconcile the file without destroying valid data.
		httpx.Fail(w, 503, "Profile index unavailable")
		return
	}
	if code != 204 && code != 208 {
		_ = os.Remove(s.file(id))
		httpx.Fail(w, code, "Profile upload rejected")
		return
	}
	slog.InfoContext(r.Context(), "Profile persisted", "task_id", id, "bytes", r.ContentLength)
	w.WriteHeader(204)
}

func (s *Server) Maintain(ctx context.Context) error {
	ids, err := s.Store.Due(ctx, cleanup)
	if err != nil {
		return err
	}
	for _, id := range ids {
		if !tasks.ValidID(id) {
			return errors.New("invalid Profile cleanup identity")
		}
		unlock := s.lock(id)
		removeErr := os.Remove(s.file(id))
		if removeErr == nil || errors.Is(removeErr, os.ErrNotExist) {
			err = s.Store.DB.ZRem(ctx, cleanup, id).Err()
		} else {
			slog.Warn("Profile cleanup deferred", "task_id", id)
			err = s.Store.DB.ZAddXX(ctx, cleanup, redis.Z{Member: id, Score: float64(time.Now().Add(30 * time.Second).UnixMilli())}).Err()
		}
		unlock()
		if err != nil {
			return err
		}
	}
	ids, err = s.Store.Due(ctx, expiring)
	if err != nil {
		return err
	}
	for _, id := range ids {
		if _, err = s.transition(ctx, id, "", "", "expire", "", ""); err != nil {
			return err
		}
	}
	return nil
}

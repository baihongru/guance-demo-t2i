package httpapi

import (
	"bytes"
	"context"
	"encoding/json"
	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
	"image"
	"image/png"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"t2i/internal/config"
	"t2i/internal/httpx"
	"t2i/internal/storage"
	"t2i/internal/tasks"
	"testing"
	"time"
)

func fixture(t *testing.T) (*Server, http.Handler) {
	t.Helper()
	r := miniredis.RunT(t)
	db := redis.NewClient(&redis.Options{Addr: r.Addr(), Protocol: 2})
	t.Cleanup(func() { db.Close() })
	store := &tasks.Store{DB: db, Groups: []string{"group-a"}, QueueTimeout: time.Minute, Retention: time.Hour, MaxActive: 8}
	if e := store.Initialize(context.Background()); e != nil {
		t.Fatal(e)
	}
	files, e := storage.New(t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	s := &Server{Config: config.Config{Username: "alice", Password: "password", WorkerToken: "worker-token", PublicOrigin: "http://example.com"}, Store: store, Files: files}
	db.Set(context.Background(), httpx.SessionKey("alice-session"), "alice", time.Hour)
	db.Set(context.Background(), httpx.SessionKey("bob-session"), "bob", time.Hour)
	return s, s.Routes()
}
func call(handler http.Handler, method, path, body, token string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	if token != "" {
		r.AddCookie(&http.Cookie{Name: "t2i_session", Value: token})
	}
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	return w
}

func TestHTTPBusinessFlowAndOwnership(t *testing.T) {
	s, h := fixture(t)
	if w := call(h, "GET", "/api/tasks", "", ""); w.Code != 401 {
		t.Fatal(w.Code)
	}
	if w := call(h, "POST", "/api/login", `{"username":"alice","password":"password"}`, ""); w.Code != 200 || !strings.Contains(w.Header().Get("Set-Cookie"), "HttpOnly") {
		t.Fatal(w.Code, w.Body.String())
	}
	w := call(h, "POST", "/api/tasks", `{"prompt":"a red house"}`, "alice-session")
	if w.Code != 202 {
		t.Fatal(w.Code, w.Body.String())
	}
	var task tasks.Task
	if e := json.Unmarshal(w.Body.Bytes(), &task); e != nil {
		t.Fatal(e)
	}
	if w = call(h, "GET", "/api/tasks/"+task.ID, "", "bob-session"); w.Code != 404 {
		t.Fatal(w.Code)
	}
	if w = call(h, "DELETE", "/api/tasks/"+task.ID, "", "bob-session"); w.Code != 404 {
		t.Fatal(w.Code)
	}
	if w = call(h, "DELETE", "/api/tasks/"+task.ID, "", "alice-session"); w.Code != 202 {
		t.Fatal(w.Code)
	}
	if w = call(h, "GET", "/api/tasks/"+task.ID, "", "alice-session"); w.Code != 404 {
		t.Fatal(w.Code)
	}
	if e := s.Maintain(context.Background()); e != nil {
		t.Fatal(e)
	}
	if s.Store.DB.Exists(context.Background(), "task:"+task.ID).Val() != 0 {
		t.Fatal("task not purged")
	}
	if w = call(h, "POST", "/api/logout", "", "alice-session"); w.Code != 204 {
		t.Fatal(w.Code)
	}
	if w = call(h, "GET", "/api/me", "", "alice-session"); w.Code != 401 {
		t.Fatal(w.Code)
	}
}

func TestImageUploadFencingAndCleanup(t *testing.T) {
	s, h := fixture(t)
	ctx := context.Background()
	job, _ := s.Store.Create(ctx, "alice", "a red house")
	worker := tasks.ID()
	tasks.Script("claim").Run(ctx, s.Store.DB, []string{"task:" + job.ID, "tasks:active"}, job.ID, worker, time.Now().UnixMilli(), 180000, 900000)
	var data bytes.Buffer
	png.Encode(&data, image.NewRGBA(image.Rect(0, 0, 256, 256)))
	send := func(worker string) *httptest.ResponseRecorder {
		r := httptest.NewRequest("PUT", "/internal/tasks/"+job.ID+"/image", bytes.NewReader(data.Bytes()))
		r.Header.Set("Authorization", "Bearer worker-token")
		r.Header.Set("X-Worker-ID", worker)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		return w
	}
	if w := send(tasks.ID()); w.Code != 409 {
		t.Fatal(w.Code, w.Body.String())
	}
	if w := send(worker); w.Code != 204 {
		t.Fatal(w.Code, w.Body.String())
	}
	if w := call(h, "GET", "/api/tasks/"+job.ID+"/image", "", "alice-session"); w.Code != 200 {
		t.Fatal(w.Code)
	}
	if w := call(h, "GET", "/api/tasks/"+job.ID+"/image", "", "bob-session"); w.Code != 404 {
		t.Fatal(w.Code)
	}
	tasks.Script("finish").Run(ctx, s.Store.DB, []string{"task:" + job.ID, "tasks:active"}, job.ID, worker, time.Now().UnixMilli(), "succeeded", "", 1)
	s.Store.Delete(ctx, job.ID, "alice")
	if e := s.Maintain(ctx); e != nil {
		t.Fatal(e)
	}
	if _, e := os.Stat(s.Files.Path(job.ID)); !os.IsNotExist(e) {
		t.Fatal("file retained", e)
	}
	if w := send(worker); w.Code < 400 {
		t.Fatal("late upload accepted")
	}
	if s.Store.DB.Exists(ctx, "task:"+job.ID).Val() != 0 {
		t.Fatal("task resurrected")
	}
}

func TestRetentionAndPartialDeletion(t *testing.T) {
	s, h := fixture(t)
	ctx := context.Background()
	job, _ := s.Store.Create(ctx, "alice", "a red house")
	os.MkdirAll(filepath.Dir(s.Files.Path(job.ID)), 0750)
	os.WriteFile(s.Files.Path(job.ID), []byte("image"), 0600)
	s.Store.DB.ZAdd(ctx, "tasks:expiry", redis.Z{Score: 1, Member: job.ID})
	if e := s.Maintain(ctx); e != nil {
		t.Fatal(e)
	}
	for _, key := range []string{"task:" + job.ID, "history:alice", "tasks:expiry", "tasks:cleanup", "owner-active:alice"} {
		if s.Store.DB.Exists(ctx, key).Val() != 0 {
			t.Fatal("retention index leak", key)
		}
	}
	job, _ = s.Store.Create(ctx, "alice", "another house")
	w := call(h, "POST", "/api/tasks/delete", `{"task_ids":["`+job.ID+`","`+strings.Repeat("f", 32)+`"]}`, "alice-session")
	var result struct {
		Accepted []string `json:"accepted"`
		Failed   []any    `json:"failed"`
	}
	json.Unmarshal(w.Body.Bytes(), &result)
	if w.Code != 200 || len(result.Accepted) != 1 || len(result.Failed) != 1 {
		t.Fatal(w.Code, w.Body.String())
	}
}

func TestValidationAndOrigin(t *testing.T) {
	_, h := fixture(t)
	for _, body := range []string{`{"prompt":"ab"}`, `{"prompt":"valid prompt","unknown":true}`, `{"prompt":"valid prompt"} {}`} {
		if w := call(h, "POST", "/api/tasks", body, "alice-session"); w.Code != 400 {
			t.Fatal(w.Code, body)
		}
	}
	r := httptest.NewRequest("POST", "/api/logout", nil)
	r.Header.Set("Origin", "https://external.invalid")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 403 {
		t.Fatal(w.Code)
	}
	if w = call(h, "GET", "/config", "", ""); w.Code != 404 {
		t.Fatal("unexpected configuration endpoint", w.Code)
	}
}

// A broken image directory must not starve later expiry pages or reset retry delay.
func TestCleanupFailureDoesNotBlockExpiryAndRetries(t *testing.T) {
	s, h := fixture(t)
	ctx := context.Background()
	s.Store.MaxActive = 500
	older, err := s.Store.Create(ctx, "alice", "visible older work")
	if err != nil {
		t.Fatal(err)
	}
	s.Store.DB.ZAdd(ctx, "history:alice", redis.Z{Score: 1, Member: older.ID})
	jobs := make([]tasks.Task, 0, 205)
	// Using a file as Root forces ENOTDIR even when the test runs as root.
	goodRoot := s.Files.Root
	brokenRoot := filepath.Join(t.TempDir(), "not-a-directory")
	if err := os.WriteFile(brokenRoot, []byte("blocked"), 0600); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 205; i++ {
		job, err := s.Store.Create(ctx, "alice", "expiry task")
		if err != nil {
			t.Fatal(err)
		}
		jobs = append(jobs, job)
		s.Store.DB.ZAdd(ctx, "tasks:expiry", redis.Z{Score: 1, Member: job.ID})
	}
	s.Files.Root = brokenRoot
	for i := 0; i < 3; i++ {
		_ = s.Maintain(ctx)
	}
	if n := s.Store.DB.ZCard(ctx, "tasks:expiry").Val(); n != 1 {
		t.Fatalf("expiry blocked: %d", n)
	}
	if n := s.Store.DB.ZCard(ctx, "tasks:cleanup").Val(); n != 205 {
		t.Fatalf("cleanup intent lost: %d", n)
	}
	w := call(h, "GET", "/api/tasks", "", "alice-session")
	var visible []tasks.Task
	if err := json.Unmarshal(w.Body.Bytes(), &visible); err != nil || w.Code != 200 || len(visible) != 1 || visible[0].ID != older.ID {
		t.Fatal("cleanup failure hid valid history", w.Code, w.Body.String(), err)
	}
	job := jobs[0]
	due := s.Store.DB.ZScore(ctx, "tasks:cleanup", job.ID).Val()
	if due <= float64(time.Now().UnixMilli()) {
		t.Fatal("retry not delayed")
	}
	if code, err := s.Store.Delete(ctx, job.ID, "alice"); err != nil || code != 202 {
		t.Fatal(code, err)
	}
	if got := s.Store.DB.ZScore(ctx, "tasks:cleanup", job.ID).Val(); got != due {
		t.Fatal("retry was reset", due, got)
	}
	// Pending records created before the index change are repaired on retry,
	// independently of the still-broken artifact filesystem.
	for _, job := range jobs {
		s.Store.DB.ZAdd(ctx, "history:alice", redis.Z{Score: 2, Member: job.ID})
		s.Store.DB.ZAdd(ctx, "tasks:cleanup", redis.Z{Score: 1, Member: job.ID})
	}
	for i := 0; i < 3; i++ {
		_ = s.Maintain(ctx)
	}
	visible, err = s.Store.History(ctx, "alice")
	if err != nil || len(visible) != 1 || visible[0].ID != older.ID {
		t.Fatal("legacy pending history was not repaired", visible, err)
	}
	s.Files.Root = goodRoot
	for _, job := range jobs {
		s.Store.DB.ZAdd(ctx, "tasks:cleanup", redis.Z{Score: 1, Member: job.ID})
	}
	for i := 0; i < 3; i++ {
		if err := s.Maintain(ctx); err != nil {
			t.Fatal(err)
		}
	}
	if n := s.Store.DB.ZCard(ctx, "tasks:cleanup").Val(); n != 0 {
		t.Fatal("cleanup did not recover", n)
	}
	if n := s.Store.DB.ZCard(ctx, "history:alice").Val(); n != 1 {
		t.Fatal("history retained", n)
	}
}

func TestAPIHasNoFrontendAndTrustsOnlyExplicitProxies(t *testing.T) {
	s, h := fixture(t)
	for _, path := range []string{"/", "/index.html", "/app.js"} {
		if got := call(h, "GET", path, "", "").Code; got != 404 {
			t.Fatal(path, got)
		}
	}
	_, network, _ := net.ParseCIDR("10.0.0.0/24")
	s.Config.TrustedProxyCIDRs = []*net.IPNet{network}
	for _, test := range []struct{ remote, forwarded, want string }{
		{"10.0.0.5:1234", "192.0.2.1", "192.0.2.1"},
		{"10.0.1.5:1234", "192.0.2.1", "10.0.1.5"},
		{"10.0.0.5:1234", "192.0.2.1, 192.0.2.2", "10.0.0.5"},
	} {
		r := httptest.NewRequest("POST", "/api/login", nil)
		r.RemoteAddr = test.remote
		r.Header.Set("X-Forwarded-For", test.forwarded)
		if got := s.clientIP(r); got != test.want {
			t.Fatal(got, test.want)
		}
	}
}

func TestBusinessAPIDoesNotProxyProfiles(t *testing.T) {
	_, handler := fixture(t)
	for _, path := range []string{"/api/tasks/0123456789abcdef0123456789abcdef/profile/view", "/api/tasks/0123456789abcdef0123456789abcdef/profile/file"} {
		if w := call(handler, "GET", path, "", "alice-session"); w.Code != 404 {
			t.Fatal("removed Profile proxy still exposed", w.Code)
		}
	}
}

func TestStudioSessionPaths(t *testing.T) {
	_, handler := fixture(t)
	for _, path := range []string{"/api/login", "/api/me", "/api/logout"} {
		method, body := "POST", ""
		if path == "/api/login" {
			body = `{"username":"alice","password":"password"}`
		}
		if path == "/api/me" {
			method = "GET"
		}
		response := call(handler, method, path, body, "alice-session")
		cookies := response.Result().Cookies()
		if len(cookies) != 2 || cookies[0].Path != "/api/" || cookies[1].Path != "/" || cookies[1].MaxAge >= 0 ||
			!cookies[0].HttpOnly || (cookies[0].MaxAge < 0) != (path == "/api/logout") {
			t.Fatalf("unexpected cookie scope on %s", path)
		}
	}
}

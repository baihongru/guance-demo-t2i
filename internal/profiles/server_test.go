package profiles

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"testing/iotest"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
	"t2i/internal/tasks"
)

func profileServer(t *testing.T) (*Server, *tasks.Store) {
	t.Helper()
	redisServer := miniredis.RunT(t)
	db := redis.NewClient(&redis.Options{Addr: redisServer.Addr(), Protocol: 2})
	t.Cleanup(func() { _ = db.Close() })
	store := &tasks.Store{DB: db, Groups: []string{"group-a"}, Retention: time.Hour, QueueTimeout: time.Minute, MaxActive: 8}
	if err := store.Initialize(t.Context()); err != nil {
		t.Fatal(err)
	}
	server, err := New(store, t.TempDir(), "worker-secret", "immutable-read-token-for-tests", t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return server, store
}

func seedExport(t *testing.T, s *Server) (tasks.Task, []byte) {
	t.Helper()
	ctx := t.Context()
	task, err := s.Store.CreateWithProfile(ctx, "owner", "business prompt", true)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now().UnixMilli()
	keys := []string{"task:" + task.ID, "tasks:active"}
	if n, err := tasks.Script("claim").Run(ctx, s.Store.DB, keys, task.ID, "worker", now, 180000, 900000).Int(); n != 1 || err != nil {
		t.Fatal(n, err)
	}
	if ok, err := s.Store.CommitImage(ctx, task.ID, "worker"); !ok || err != nil {
		t.Fatal(ok, err)
	}
	if n, err := tasks.Script("finish").Run(ctx, s.Store.DB, keys, task.ID, "worker", now+1, "succeeded", "", 1, "exporting", 60000).Int(); n != 1 || err != nil {
		t.Fatal(n, err)
	}
	var body bytes.Buffer
	zipped := gzip.NewWriter(&body)
	_, err = fmt.Fprintf(zipped, `{"t2i":{"task_id":%q,"group_id":%q,"worker_id":"worker","service.instance.id":"inference-child","steps":12},"traceEvents":[{"name":"aten::add","cat":"cpu_op","ph":"X","ts":100,"dur":200,"pid":1,"tid":1}]}`, task.ID, task.Group)
	if err != nil || zipped.Close() != nil {
		t.Fatal("gzip fixture could not be generated")
	}
	return task, body.Bytes()
}

func TestInvalidTraceCannotBecomeReady(t *testing.T) {
	s, store := profileServer(t)
	task, artifact := seedExport(t, s)
	_, meta, err := inspect(bytes.NewReader(artifact))
	if err != nil {
		t.Fatal(err)
	}
	valid := `"traceEvents":[{"name":"aten::add","cat":"cpu_op","ph":"X","ts":1,"dur":4}]`
	for name, body := range map[string]string{
		"truncated events":               `"traceEvents":[{`,
		"empty events":                   `"traceEvents":[]}`,
		"duplicate events":               valid + `,"traceEvents":[]}`,
		"trailing document":              valid + `}{}`,
		"trailing data after whitespace": valid + `}` + strings.Repeat(" ", maxJSONValue+1) + "x",
	} {
		t.Run(name, func(t *testing.T) {
			var compressed bytes.Buffer
			z := gzip.NewWriter(&compressed)
			if _, err := fmt.Fprintf(z, `{"t2i":%s,%s`, meta, body); err != nil {
				t.Fatal(err)
			}
			if err := z.Close(); err != nil {
				t.Fatal(err)
			}
			w := request(s.Routes(), "PUT", "/internal/profiles/"+task.ID, s.WorkerToken, "worker", compressed.Bytes())
			got, err := store.Get(t.Context(), task.ID)
			if w.Code != 422 || err != nil || got.Profile != "exporting" {
				t.Fatal(w.Code, got.Profile, err)
			}
			if _, err := os.Stat(s.file(task.ID)); !os.IsNotExist(err) {
				t.Fatal("invalid trace was written", err)
			}
		})
	}
}

func TestEventSizeBoundary(t *testing.T) {
	const base = `{"cat":"cpu_op","name":"%s","ph":"X","ts":1,"dur":1}`
	for _, size := range []int{maxJSONValue - 1, maxJSONValue, maxJSONValue + 1} {
		name := strings.Repeat("a", size-len(fmt.Sprintf(base, "")))
		var body bytes.Buffer
		z := gzip.NewWriter(&body)
		_, err := fmt.Fprintf(z, `{"t2i":{},"traceEvents":[{},`+base+`]}`, name)
		if err != nil || z.Close() != nil {
			t.Fatal("building trace fixture")
		}
		_, _, err = inspect(&body)
		if (err == nil) != (size <= maxJSONValue) {
			t.Fatalf("encoded event size %d: %v", size, err)
		}
	}
}

func TestStagingFailureClassification(t *testing.T) {
	file, err := os.CreateTemp(t.TempDir(), "staging")
	if err != nil {
		t.Fatal(err)
	}
	file.Close()
	r := httptest.NewRequest("PUT", "/", strings.NewReader("body"))
	w := httptest.NewRecorder()
	if stageUpload(w, r, file, io.Discard) || w.Code != 503 {
		t.Fatal(w.Code)
	}
	r.Body = io.NopCloser(iotest.ErrReader(io.ErrUnexpectedEOF))
	w = httptest.NewRecorder()
	if stageUpload(w, r, file, io.Discard) || w.Code != 400 {
		t.Fatal(w.Code)
	}
}

func TestViewShellSurvivesMissingTaskAndIndexOutage(t *testing.T) {
	s, store := profileServer(t)
	id := strings.Repeat("a", 32)
	for _, want := range []int{404, 503} {
		if want == 503 {
			store.DB.Close()
		}
		entry := request(s.Routes(), "GET", "/profiles/view?task_id="+id+"&token="+s.ReadToken, "", "", nil)
		if entry.Code != 200 || !strings.Contains(entry.Body.String(), "/profiles/view.js") {
			t.Fatal(entry.Code)
		}
		detail := request(s.Routes(), "GET", "/profiles/tasks/"+id+"/detail", s.ReadToken, "", nil)
		if detail.Code != want {
			t.Fatal(detail.Code)
		}
	}
}

func request(handler http.Handler, method, target, token, worker string, body []byte) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, target, bytes.NewReader(body))
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	r.Header.Set("X-Worker-ID", worker)
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	return w
}

func TestReadUploadOwnershipAndDurableDeletion(t *testing.T) {
	s, store := profileServer(t)
	task, gzip := seedExport(t, s)
	handler := s.Routes()
	uri := "/internal/profiles/" + task.ID
	browser := "/profiles/tasks/" + task.ID
	tests := []struct {
		method, path, token, worker string
		body                        []byte
		code                        int
	}{
		{"GET", "/profiles/view?task_id=" + task.ID, "", "", nil, 200},
		{"GET", "/profiles/view?task_id=" + task.ID + "&token=invalid", "", "", nil, 401},
		{"GET", "/profiles/view?task_id=" + task.ID + "&token=" + s.ReadToken, "", "", nil, 200},
		{"GET", browser + "/file", s.ReadToken, "", nil, 409},
		{"PUT", uri, s.ReadToken, "worker", gzip, 401},
		{"PUT", uri, s.WorkerToken, "other", gzip, 403},
		{"PUT", uri, s.WorkerToken, "worker", []byte("not gzip"), 422},
		{"PUT", uri, s.WorkerToken, "worker", gzip, 204},
		{"PUT", uri, s.WorkerToken, "worker", gzip, 204},
		{"GET", browser + "/file", s.WorkerToken, "", nil, 401},
		{"GET", browser + "/file", "", "", nil, 401},
	}
	for _, test := range tests {
		if w := request(handler, test.method, test.path, test.token, test.worker, test.body); w.Code != test.code {
			t.Fatalf("%s %s status=%d want %d: %s", test.method, test.path, w.Code, test.code, w.Body)
		}
	}
	got := request(handler, "GET", browser+"/file", s.ReadToken, "", nil)
	if got.Code != 200 || !bytes.Equal(got.Body.Bytes(), gzip) {
		t.Fatal("compressed attachment differs", got.Code)
	}
	detail := request(handler, "GET", browser+"/detail", s.ReadToken, "", nil)
	var record struct {
		Status   string          `json:"profile_status"`
		Metadata json.RawMessage `json:"profile_metadata"`
	}
	if err := json.Unmarshal(detail.Body.Bytes(), &record); err != nil {
		t.Fatal(err)
	}
	_, metadata, err := inspect(bytes.NewReader(gzip))
	if err != nil || detail.Code != 200 || record.Status != "ready" || !bytes.Equal(record.Metadata, metadata) {
		t.Fatal("record does not match embedded metadata", detail.Code, err)
	}
	// The service can be offline while the task is deleted and purged.
	ctx := t.Context()
	for range 2 {
		if code, err := store.Delete(ctx, task.ID, "owner"); code != 202 || err != nil {
			t.Fatal(code, err)
		}
	}
	if err := store.Purge(ctx, task.ID); err != nil {
		t.Fatal(err)
	}
	if code := request(handler, "PUT", uri, s.WorkerToken, "worker", gzip).Code; code != 404 {
		t.Fatal("late upload allowed", code)
	}
	if code := request(handler, "GET", browser+"/file", s.ReadToken, "", nil).Code; code != 404 {
		t.Fatal("deleted profile visible", code)
	}
	restarted, err := New(store, s.Directory, s.WorkerToken, s.ReadToken, s.Assets)
	if err != nil {
		t.Fatal(err)
	}
	for range 2 {
		if err := restarted.Maintain(ctx); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := os.Stat(s.file(task.ID)); !os.IsNotExist(err) || store.DB.ZCard(ctx, cleanup).Val() != 0 {
		t.Fatal("did not physically reclaim", err)
	}
}

type pausedUpload struct {
	io.Reader
	started chan struct{}
	resume  chan struct{}
}

func (r *pausedUpload) Read(p []byte) (int, error) {
	select {
	case <-r.started:
	default:
		close(r.started)
	}
	<-r.resume
	return r.Reader.Read(p)
}
func (r *pausedUpload) Close() error { return nil }

func TestDeleteWinsAgainstUploadStagedBeforeDeletion(t *testing.T) {
	s, store := profileServer(t)
	task, gzip := seedExport(t, s)
	body := &pausedUpload{Reader: bytes.NewReader(gzip), started: make(chan struct{}), resume: make(chan struct{})}
	req := httptest.NewRequest("PUT", "/internal/profiles/"+task.ID, body)
	req.ContentLength = int64(len(gzip))
	req.Header.Set("Authorization", "Bearer "+s.WorkerToken)
	req.Header.Set("X-Worker-ID", "worker")
	done := make(chan int, 1)
	go func() { w := httptest.NewRecorder(); s.Routes().ServeHTTP(w, req); done <- w.Code }()
	select {
	case <-body.started:
	case <-time.After(time.Second):
		close(body.resume)
		t.Fatal("upload never entered staging")
	}
	code, err := store.Delete(t.Context(), task.ID, "owner")
	close(body.resume)
	if code != 202 || err != nil {
		t.Fatal(code, err)
	}
	if code = <-done; code != 404 {
		t.Fatal("staged upload survived task deletion", code)
	}
	if _, err := os.Stat(s.file(task.ID)); !os.IsNotExist(err) {
		t.Fatal("file survived rejected upload", err)
	}
}

func TestInterruptedExportReconciliationKeepsBusinessResult(t *testing.T) {
	s, store := profileServer(t)
	task, gzip := seedExport(t, s)
	ctx := context.Background()
	if err := os.WriteFile(s.file(task.ID), gzip, 0600); err != nil {
		t.Fatal(err)
	}
	if err := store.DB.ZAdd(ctx, expiring, redis.Z{Member: task.ID, Score: 1}).Err(); err != nil {
		t.Fatal(err)
	}
	for range 2 {
		if err := s.Maintain(ctx); err != nil {
			t.Fatal(err)
		}
	}
	status, err := store.Get(ctx, task.ID)
	if err != nil || status.Status != "succeeded" || status.Profile != "failed" || status.ProfileError != "export_interrupted" {
		t.Fatal(status, err)
	}
	if _, err := os.Stat(s.file(task.ID)); !os.IsNotExist(err) {
		t.Fatal("interrupted export was not reclaimed", err)
	}
}

func TestLegacyRunningExportReclaimsUncommittedFile(t *testing.T) {
	s, store := profileServer(t)
	task, artifact := seedExport(t, s)
	ctx := t.Context()
	// Recreate the window where the file was renamed while execution had not
	// committed its business result, and the Profile process stopped.
	if err := store.DB.HSet(ctx, "task:"+task.ID, "status", "running").Err(); err != nil {
		t.Fatal(err)
	}
	if err := store.DB.ZAdd(ctx, "tasks:active", redis.Z{Member: task.ID, Score: 1}).Err(); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(s.file(task.ID), artifact, 0600); err != nil {
		t.Fatal(err)
	}
	if err := store.Timeout(ctx, task.ID); err != nil {
		t.Fatal(err)
	}
	if err := s.Maintain(ctx); err != nil {
		t.Fatal(err)
	}
	status, err := store.Get(ctx, task.ID)
	if err != nil || status.Status != "failed" || status.Profile != "failed" || status.ProfileError != "execution_timeout" {
		t.Fatal(status, err)
	}
	if _, err := os.Stat(s.file(task.ID)); !os.IsNotExist(err) {
		t.Fatal("timed-out upload was not reclaimed", err)
	}
}

func TestStandaloneViewerProtectsPerfettoAndSeparatesCredentials(t *testing.T) {
	s, _ := profileServer(t)
	task, _ := seedExport(t, s)
	if err := os.WriteFile(s.Assets+"/index.html", []byte("pinned Perfetto"), 0600); err != nil {
		t.Fatal(err)
	}
	handler := s.Routes()
	shell := request(handler, "GET", "/profiles/view?task_id="+task.ID, "", "", nil)
	if shell.Code != 200 || len(shell.Result().Cookies()) != 0 || strings.Contains(shell.Body.String(), s.ReadToken) {
		t.Fatal("clean entry must serve only the public shell")
	}
	for _, path := range []string{"/profiles/perfetto/", "/profiles/perfetto/index.html"} {
		if w := request(handler, "GET", path, "", "", nil); w.Code != 401 {
			t.Fatal("unprotected Perfetto", w.Code)
		}
	}
	entry := request(handler, "GET", "/profiles/view?task_id="+task.ID+"&token="+s.ReadToken, "", "", nil)
	cookies := entry.Result().Cookies()
	if entry.Code != 200 || len(cookies) != 1 || !cookies[0].HttpOnly || cookies[0].Path != "/profiles/perfetto/" || cookies[0].SameSite != http.SameSiteStrictMode {
		t.Fatal("invalid asset authentication cookie", entry.Code)
	}
	if strings.Contains(entry.Body.String(), s.ReadToken) || entry.Header().Get("Referrer-Policy") != "no-referrer" {
		t.Fatal("viewer leaks credential")
	}
	for path, want := range map[string]int{
		"/profiles/perfetto/":                     200,
		"/profiles/tasks/" + task.ID + "/detail":  401,
		"/profiles/tasks/" + task.ID + "/file":    401,
		"/internal/profiles/" + task.ID + "/view": 404,
	} {
		r := httptest.NewRequest("GET", path, nil)
		r.AddCookie(cookies[0])
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, r)
		if w.Code != want {
			t.Fatal(path, w.Code, want)
		}
	}
}

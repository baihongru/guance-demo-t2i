package telemetry_test

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"
	metricsvc "go.opentelemetry.io/proto/otlp/collector/metrics/v1"
	tracesvc "go.opentelemetry.io/proto/otlp/collector/trace/v1"
	commonpb "go.opentelemetry.io/proto/otlp/common/v1"
	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
	"google.golang.org/protobuf/proto"
	"t2i/internal/config"
	"t2i/internal/httpapi"
	"t2i/internal/storage"
	"t2i/internal/tasks"
	"t2i/internal/telemetry"
)

const parent = "00-12345678901234567890123456789012-1234567890123456-01"
const sensitive = "PRIVATE-CONTENT-NOT-TELEMETRY"

type delivery struct {
	path, header string
	body         []byte
}
type receiver struct {
	mu         sync.Mutex
	deliveries []delivery
	server     *httptest.Server
}

func newReceiver(t *testing.T) *receiver {
	r := &receiver{}
	r.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		body, err := io.ReadAll(req.Body)
		if err != nil {
			return
		}
		r.mu.Lock()
		r.deliveries = append(r.deliveries, delivery{req.URL.Path, req.Header.Get("X-Test"), body})
		r.mu.Unlock()
		w.Header().Set("Content-Type", "application/x-protobuf")
	}))
	t.Cleanup(r.server.Close)
	return r
}
func isolate(t *testing.T) {
	for _, entry := range os.Environ() {
		key, _, _ := strings.Cut(entry, "=")
		if strings.HasPrefix(key, "OTEL_") {
			t.Setenv(key, "")
		}
	}
	for key, value := range map[string]string{
		"OTEL_SDK_DISABLED": "false", "OTEL_SERVICE_NAME": "api-test", "OTEL_RESOURCE_ATTRIBUTES": "service.name=overridden,deployment.environment.name=test,service.version=test-version",
		"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf", "OTEL_EXPORTER_OTLP_TIMEOUT": "100", "OTEL_BSP_EXPORT_TIMEOUT": "100", "OTEL_BLRP_EXPORT_TIMEOUT": "100", "OTEL_METRIC_EXPORT_TIMEOUT": "100",
		"OTEL_METRIC_EXPORT_INTERVAL": "60000", "OTEL_BSP_SCHEDULE_DELAY": "60000", "OTEL_BLRP_SCHEDULE_DELAY": "60000",
	} {
		t.Setenv(key, value)
	}
}
func app(t *testing.T, runtime *telemetry.Runtime) (*httpapi.Server, http.Handler) {
	db := redis.NewClient(&redis.Options{Addr: miniredis.RunT(t).Addr(), Protocol: 2})
	t.Cleanup(func() { _ = db.Close() })
	runtime.InstrumentRedis(db)
	store := &tasks.Store{DB: db, Groups: []string{"group-a"}, QueueTimeout: time.Minute, Retention: time.Hour, MaxActive: 128}
	if err := store.Initialize(context.Background()); err != nil {
		t.Fatal(err)
	}
	files, err := storage.New(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	s := &httpapi.Server{Store: store, Files: files, Config: config.Config{Username: "demo", Password: sensitive, PublicOrigin: "http://example.com"}}
	return s, s.Routes()
}
func request(t *testing.T, h http.Handler, method, path, body, cookie, traceparent string, status int) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	req.Header.Set("Authorization", sensitive)
	req.Header.Set("User-Agent", sensitive)
	req.Header.Set("Baggage", "private="+sensitive)
	req.Header.Set("Traceparent", traceparent)
	if cookie != "" {
		req.Header.Set("Cookie", cookie)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	if w.Code != status {
		t.Fatalf("%s %s: %d %s", method, path, w.Code, w.Body.String())
	}
	return w
}
func shutdown(t *testing.T, r *telemetry.Runtime) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if err := r.Shutdown(ctx); err != nil {
		t.Fatal(err)
	}
}
func attr(items []*commonpb.KeyValue, key string) string {
	for _, a := range items {
		if a.Key == key {
			return a.Value.GetStringValue()
		}
	}
	return ""
}

func TestActualOTLPBusinessPropagationRoutesAndPrivacy(t *testing.T) {
	isolate(t)
	recv := newReceiver(t)
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", recv.server.URL+"/base/")
	// Since SDK 1.48, the explicit URL scheme must win over INSECURE.
	t.Setenv("OTEL_EXPORTER_OTLP_INSECURE", "false")
	t.Setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", recv.server.URL+"/explicit-traces")
	t.Setenv("OTEL_EXPORTER_OTLP_HEADERS", "X-Test=common")
	t.Setenv("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "X-Test=trace-only")
	r := telemetry.Start(context.Background())
	t.Cleanup(func() { shutdown(t, r) })
	s, h := app(t, r)
	var logs bytes.Buffer
	slog.SetDefault(slog.New(telemetry.LogHandler(&logs)))
	login := request(t, h, "POST", "/api/login", `{"username":"demo","password":"`+sensitive+`"}`, "", parent, 200)
	cookie := login.Result().Cookies()[0].String()
	created := request(t, h, "POST", "/api/tasks", `{"prompt":"`+sensitive+`"}`, cookie, parent, 202)
	var task tasks.Task
	if err := json.Unmarshal(created.Body.Bytes(), &task); err != nil {
		t.Fatal(err)
	}
	request(t, h, "GET", "/api/tasks/"+task.ID+"?token="+sensitive, "", cookie, parent, 200)
	request(t, h, "GET", "/api/tasks/"+strings.Repeat("b", 32), "", cookie, parent, 404)
	request(t, h, "GET", "/api/tasks", "", cookie, parent, 200)
	request(t, h, "POST", "/api/tasks", `{"prompt":"`+sensitive+`"}`, cookie, strings.TrimSuffix(parent, "01")+"00", 202)
	messages, err := s.Store.DB.XRange(context.Background(), tasks.QueueKey("group-a"), "-", "+").Result()
	if err != nil || len(messages) != 2 {
		t.Fatal(err, len(messages))
	}
	carrier := propagation.MapCarrier{}
	if err := json.Unmarshal([]byte(messages[0].Values["otel_context"].(string)), &carrier); err != nil {
		t.Fatal(err)
	}
	propagated := trace.SpanContextFromContext(otel.GetTextMapPropagator().Extract(context.Background(), carrier))
	if !propagated.IsValid() || propagated.TraceID().String() != "12345678901234567890123456789012" || len(carrier) != 1 {
		t.Fatal("bad propagated context", carrier)
	}
	request(t, h, "DELETE", "/api/tasks/"+task.ID, "", cookie, parent, 202)
	if err := s.Maintain(context.Background()); err != nil {
		t.Fatal(err)
	}
	shutdown(t, r)
	recv.mu.Lock()
	defer recv.mu.Unlock()
	var spans []*tracepb.Span
	metricNames := map[string]bool{}
	var routeSeen, logSeen bool
	paths := map[string]bool{}
	for _, d := range recv.deliveries {
		if bytes.Contains(d.body, []byte(sensitive)) {
			t.Fatalf("sensitive data exported on %s", d.path)
		}
		paths[d.path] = true
		switch d.path {
		case "/explicit-traces":
			if d.header != "trace-only" {
				t.Fatal("trace header precedence")
			}
			data := new(tracesvc.ExportTraceServiceRequest)
			if err := proto.Unmarshal(d.body, data); err != nil {
				t.Fatal(err)
			}
			for _, rs := range data.ResourceSpans {
				if attr(rs.Resource.Attributes, "service.name") != "api-test" || attr(rs.Resource.Attributes, "deployment.environment.name") != "test" {
					t.Fatal("resource precedence")
				}
				for _, scope := range rs.ScopeSpans {
					spans = append(spans, scope.Spans...)
				}
			}
		case "/base/v1/metrics":
			if d.header != "common" {
				t.Fatal("metric header")
			}
			data := new(metricsvc.ExportMetricsServiceRequest)
			if err := proto.Unmarshal(d.body, data); err != nil {
				t.Fatal(err)
			}
			for _, rs := range data.ResourceMetrics {
				for _, scope := range rs.ScopeMetrics {
					for _, m := range scope.Metrics {
						metricNames[m.Name] = true
						if m.Name == "http.server.request.duration" {
							for _, point := range m.GetHistogram().DataPoints {
								route := attr(point.Attributes, "http.route")
								if strings.Contains(route, task.ID) {
									t.Fatal("raw task ID in metric route")
								}
								if route == "/api/tasks/{id}" {
									routeSeen = true
								}
								for _, a := range point.Attributes {
									if a.Key == "url.full" || a.Key == "url.path" || a.Key == "user_agent.original" {
										t.Fatal("unbounded HTTP metric attribute", a.Key)
									}
								}
							}
						}
					}
				}
			}
		default:
			t.Fatal("incorrect OTLP path", d.path)
		}
	}
	for _, line := range strings.Split(strings.TrimSpace(logs.String()), "\n") {
		var record map[string]any
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatal(err)
		}
		if record["msg"] == "task published" && record["task_id"] == task.ID {
			if record["trace_id"] != "12345678901234567890123456789012" || len(record["span_id"].(string)) != 16 {
				t.Fatal("stdout log correlation")
			}
			logSeen = true
		}
	}
	if strings.Contains(logs.String(), sensitive) {
		t.Fatal("sensitive stdout log")
	}
	var server, producer *tracepb.Span
	servers := 0
	redisSeen := false
	maintenance := false
	for _, span := range spans {
		if span.Kind == tracepb.Span_SPAN_KIND_SERVER && span.Name == "POST /api/tasks" {
			server = span
			servers++
		}
		if span.Kind == tracepb.Span_SPAN_KIND_PRODUCER {
			producer = span
		}
		if span.Name == "tasks maintain" {
			maintenance = true
			if len(span.ParentSpanId) != 0 {
				t.Fatal("maintenance inherited request")
			}
		}
		if attr(span.Attributes, "db.system") == "redis" {
			redisSeen = true
			if attr(span.Attributes, "db.statement") != "" {
				t.Fatal("redis statement enabled")
			}
		}
		if span.Name == "GET /api/tasks/{id}" && attr(span.Attributes, "http.route") != "/api/tasks/{id}" {
			t.Fatal("missing span route")
		}
	}
	if servers != 1 || server == nil || producer == nil || !redisSeen || !maintenance || !routeSeen || !logSeen || len(paths) != 2 {
		t.Fatalf("missing signals: servers=%d redis=%v maintenance=%v route=%v logs=%v paths=%v metrics=%v", servers, redisSeen, maintenance, routeSeen, logSeen, paths, metricNames)
	}
	if !bytes.Equal(server.SpanId, producer.ParentSpanId) || hex.EncodeToString(producer.SpanId) != propagated.SpanID().String() || hex.EncodeToString(server.ParentSpanId) != "1234567890123456" {
		t.Fatal("broken W3C server/producer parent chain")
	}
	for _, name := range []string{"go.goroutine.count", "process.cpu.time", "process.uptime"} {
		if !metricNames[name] {
			t.Fatal("missing metric", name)
		}
	}
}

func TestDisabledInvalidAndUnreachableDoNotChangeBusiness(t *testing.T) {
	for _, mode := range []string{"disabled", "none", "invalid-endpoint", "unsupported-protocol", "invalid-ca", "invalid-client-cert", "unreachable", "grpc-unreachable"} {
		t.Run(mode, func(t *testing.T) {
			isolate(t)
			recv := newReceiver(t)
			t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", recv.server.URL)
			switch mode {
			case "disabled":
				t.Setenv("OTEL_SDK_DISABLED", "TRUE")
			case "none":
				for _, s := range []string{"TRACES", "METRICS", "LOGS"} {
					t.Setenv("OTEL_"+s+"_EXPORTER", "none")
				}
			case "invalid-endpoint":
				t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "://bad")
			case "unsupported-protocol":
				t.Setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "not-a-protocol")
			case "invalid-ca":
				t.Setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", t.TempDir()+"/missing.pem")
			case "invalid-client-cert":
				t.Setenv("OTEL_EXPORTER_OTLP_CLIENT_KEY", t.TempDir()+"/missing.key")
			case "grpc-unreachable":
				t.Setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
				t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
			case "unreachable":
				t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
			}
			r := telemetry.Start(context.Background())
			s, h := app(t, r)
			login := request(t, h, "POST", "/api/login", `{"username":"demo","password":"`+sensitive+`"}`, "", parent, 200)
			cookie := login.Result().Cookies()[0].String()
			request(t, h, "POST", "/api/tasks", `{"prompt":"`+sensitive+`"}`, cookie, parent, 202)
			if count := s.Store.DB.XLen(context.Background(), tasks.QueueKey("group-a")).Val(); count != 1 {
				t.Fatal("business repeated", count)
			}
			request(t, h, "GET", "/api/tasks", "", cookie, parent, 200)
			begin := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
			_ = r.Shutdown(ctx)
			cancel()
			if time.Since(begin) > time.Second {
				t.Fatal("unbounded shutdown")
			}
			recv.mu.Lock()
			defer recv.mu.Unlock()
			if len(recv.deliveries) != 0 {
				t.Fatal("disabled/misconfigured signal exported")
			}
		})
	}
}

func TestFullQueueAndShutdownDeadlineDoNotBlockRequests(t *testing.T) {
	isolate(t)
	entered := make(chan struct{}, 1)
	release := make(chan struct{})
	recv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		select {
		case entered <- struct{}{}:
		default:
		}
		select {
		case <-release:
		case <-r.Context().Done():
		}
	}))
	defer recv.Close()
	defer close(release)
	for key, value := range map[string]string{"OTEL_EXPORTER_OTLP_ENDPOINT": recv.URL, "OTEL_METRICS_EXPORTER": "none", "OTEL_LOGS_EXPORTER": "none", "OTEL_BSP_MAX_QUEUE_SIZE": "1", "OTEL_BSP_MAX_EXPORT_BATCH_SIZE": "1", "OTEL_BSP_SCHEDULE_DELAY": "1", "OTEL_EXPORTER_OTLP_TIMEOUT": "5000", "OTEL_BSP_EXPORT_TIMEOUT": "5000"} {
		t.Setenv(key, value)
	}
	r := telemetry.Start(context.Background())
	_, h := app(t, r)
	request(t, h, "GET", "/api/me", "", "", parent, 401)
	select {
	case <-entered:
	case <-time.After(time.Second):
		t.Fatal("export did not start")
	}
	start := time.Now()
	for i := 0; i < 100; i++ {
		request(t, h, "GET", "/api/me", "", "", parent, 401)
	}
	if time.Since(start) > time.Second {
		t.Fatal("full exporter queue blocked business")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	start = time.Now()
	err := r.Shutdown(ctx)
	if err == nil || time.Since(start) > time.Second {
		t.Fatal("shutdown deadline not observed", err)
	}
}

// A fresh process is necessary: the official default Resource is cached once.
func TestHTTPResourceAndTenSecondMetrics(t *testing.T) {
	mode := os.Getenv("T2I_RESOURCE_TEST_CHILD")
	if mode == "" {
		for _, value := range []string{"generated", "explicit"} {
			t.Run(value, func(t *testing.T) {
				cmd := exec.Command(os.Args[0], "-test.run=^TestHTTPResourceAndTenSecondMetrics$", "-test.timeout=30s")
				cmd.Env = append(os.Environ(), "T2I_RESOURCE_TEST_CHILD="+value)
				if output, err := cmd.CombinedOutput(); err != nil {
					t.Fatalf("%v: %s", err, output)
				}
			})
		}
		return
	}
	isolate(t)
	recv := newReceiver(t)
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", recv.server.URL+"/otel")
	t.Setenv("OTEL_METRIC_EXPORT_INTERVAL", "10000")
	t.Setenv("OTEL_GO_X_RESOURCE", "true")
	attributes := "deployment.environment.name=test,k8s.namespace.name=test-ns,k8s.pod.name=api-pod,k8s.pod.uid=pod-uid,k8s.node.name=test-node,k8s.deployment.name=api,k8s.container.name=api,host=test-node,pod_name=api-pod,pod_namespace=test-ns"
	if mode == "explicit" {
		attributes += ",service.instance.id=explicit-instance"
		t.Setenv("OTEL_METRICS_EXPORTER", "none")
	}
	t.Setenv("OTEL_RESOURCE_ATTRIBUTES", attributes)
	started := time.Now()
	r := telemetry.Start(context.Background())
	t.Cleanup(func() { shutdown(t, r) })
	_, span := otel.Tracer("resource-acceptance").Start(context.Background(), "resource check")
	span.End()
	if mode == "generated" {
		// Observe a periodic batch before Shutdown/ForceFlush, so the configured
		// interval is tested instead of mistaking a final flush for scheduling.
		deadline := time.Now().Add(20 * time.Second)
		found := false
		for time.Now().Before(deadline) {
			recv.mu.Lock()
			for _, d := range recv.deliveries {
				if d.path == "/otel/v1/metrics" {
					found = true
				}
			}
			recv.mu.Unlock()
			if found {
				break
			}
			time.Sleep(20 * time.Millisecond)
		}
		if !found || time.Since(started) < 9*time.Second {
			t.Fatal("10 second periodic metric export not observed")
		}
	}
	shutdown(t, r)
	recv.mu.Lock()
	defer recv.mu.Unlock()
	instance := ""
	check := func(attrs []*commonpb.KeyValue) {
		for _, pair := range strings.Split(attributes, ",") {
			key, value, _ := strings.Cut(pair, "=")
			if attr(attrs, key) != value {
				t.Fatalf("resource %s missing or changed", key)
			}
		}
		id := attr(attrs, "service.instance.id")
		if mode == "generated" && len(id) != 36 {
			t.Fatal("experimental default instance ID missing")
		}
		if instance != "" && instance != id {
			t.Fatal("signals must share the same Resource instance")
		}
		instance = id
	}
	seen := map[string]bool{}
	for _, d := range recv.deliveries {
		seen[d.path] = true
		switch d.path {
		case "/otel/v1/traces":
			data := new(tracesvc.ExportTraceServiceRequest)
			if err := proto.Unmarshal(d.body, data); err != nil {
				t.Fatal(err)
			}
			for _, rs := range data.ResourceSpans {
				check(rs.Resource.Attributes)
			}
		case "/otel/v1/metrics":
			data := new(metricsvc.ExportMetricsServiceRequest)
			if err := proto.Unmarshal(d.body, data); err != nil {
				t.Fatal(err)
			}
			for _, rs := range data.ResourceMetrics {
				check(rs.Resource.Attributes)
			}
		default:
			t.Fatalf("unexpected HTTP export path %s", d.path)
		}
	}
	if !seen["/otel/v1/traces"] || (mode == "generated" && !seen["/otel/v1/metrics"]) {
		t.Fatal("missing HTTP signal")
	}
}

// The removed OTEL_GO_X_CARDINALITY_LIMIT knob must not be needed to keep
// memory bounded: the assembled SDK uses its supported default limit.
func TestMetricCardinalityOverflowPreservesMeasurements(t *testing.T) {
	isolate(t)
	recv := newReceiver(t)
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", recv.server.URL)
	t.Setenv("OTEL_TRACES_EXPORTER", "none")
	r := telemetry.Start(context.Background())
	t.Cleanup(func() { shutdown(t, r) })
	counter, err := otel.Meter("cardinality-acceptance").Int64Counter("test.cardinality")
	if err != nil {
		t.Fatal(err)
	}
	for i := range 2100 {
		counter.Add(context.Background(), 1, metric.WithAttributes(attribute.Int("test.dimension", i)))
	}
	shutdown(t, r)
	recv.mu.Lock()
	defer recv.mu.Unlock()
	var points int
	var total, overflow int64
	for _, d := range recv.deliveries {
		data := new(metricsvc.ExportMetricsServiceRequest)
		if err := proto.Unmarshal(d.body, data); err != nil {
			t.Fatal(err)
		}
		for _, rs := range data.ResourceMetrics {
			for _, scope := range rs.ScopeMetrics {
				for _, m := range scope.Metrics {
					if m.Name != "test.cardinality" {
						continue
					}
					for _, point := range m.GetSum().DataPoints {
						points++
						total += point.GetAsInt()
						for _, a := range point.Attributes {
							if a.Key == "otel.metric.overflow" && a.Value.GetBoolValue() {
								overflow += point.GetAsInt()
							}
						}
					}
				}
			}
		}
	}
	if points > 2000 || total != 2100 || overflow == 0 {
		t.Fatalf("unbounded or lost measurements: points=%d total=%d overflow=%d", points, total, overflow)
	}
}

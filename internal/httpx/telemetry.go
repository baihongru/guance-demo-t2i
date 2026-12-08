package httpx

import (
	"context"
	"go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp"
	semconv "go.opentelemetry.io/otel/semconv/v1.45.0"
	"net/http"
	"net/url"
	"strings"
)

type originalRequestKey struct{}

// Observe resolves a registered template before instrumentation, including failures
// in the security middleware. Only a scrubbed request reaches instrumentation;
// business handlers still receive the original request and the instrumented body.
func Observe(mux *http.ServeMux, next http.Handler) http.Handler {
	business := http.HandlerFunc(func(w http.ResponseWriter, safe *http.Request) {
		original := safe.Context().Value(originalRequestKey{}).(*http.Request)
		actual := original.WithContext(safe.Context())
		actual.Body = safe.Body
		// otelhttp reads Pattern for spans; its metric labeler is the standard
		// extension point for attributes applied to every HTTP instrument.
		if _, route, found := strings.Cut(safe.Pattern, " "); found {
			labeler, _ := otelhttp.LabelerFromContext(safe.Context())
			labeler.Add(semconv.HTTPRoute(route))
		}
		next.ServeHTTP(w, actual)
	})
	instrumented := otelhttp.NewHandler(business, "HTTP", otelhttp.WithSpanNameFormatter(func(_ string, r *http.Request) string {
		if r.Pattern != "" {
			return r.Method + " " + r.URL.Path
		}
		return "HTTP"
	}))
	return http.HandlerFunc(func(w http.ResponseWriter, original *http.Request) {
		_, pattern := mux.Handler(original)
		_, route, found := strings.Cut(pattern, " ")
		if !found {
			route = ""
		}
		safe := original.Clone(context.WithValue(original.Context(), originalRequestKey{}, original))
		safe.Pattern = pattern
		safe.URL = &url.URL{Path: route}
		safe.RequestURI, safe.Host, safe.RemoteAddr = route, "", ""
		switch safe.Method {
		case "GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "CONNECT", "TRACE":
		default:
			safe.Method = "OTHER"
		}
		safe.Header = make(http.Header)
		for _, key := range []string{"Traceparent", "Tracestate"} {
			safe.Header[key] = original.Header.Values(key)
		}
		instrumented.ServeHTTP(w, safe)
	})
}

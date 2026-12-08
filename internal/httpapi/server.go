package httpapi

import (
	"context"
	"errors"
	"log/slog"
	"net"
	"net/http"
	"t2i/internal/httpx"
	"time"

	"github.com/redis/go-redis/v9"
	"t2i/internal/config"
	"t2i/internal/storage"
	"t2i/internal/tasks"
)

type Server struct {
	Config config.Config
	Store  *tasks.Store
	Files  *storage.Files
}

func (s *Server) owner(w http.ResponseWriter, r *http.Request) (string, bool) {
	c, err := r.Cookie("t2i_session")
	if err != nil {
		httpx.Fail(w, 401, "请先登录")
		return "", false
	}
	u, err := s.Store.DB.Get(r.Context(), httpx.SessionKey(c.Value)).Result()
	if errors.Is(err, redis.Nil) {
		httpx.Fail(w, 401, "登录已过期")
		return "", false
	}
	if err != nil {
		httpx.Fail(w, 503, "会话服务暂不可用")
		return "", false
	}
	return u, true
}
func (s *Server) task(w http.ResponseWriter, r *http.Request) (tasks.Task, bool) {
	owner, ok := s.owner(w, r)
	if !ok {
		return tasks.Task{}, false
	}
	id := r.PathValue("id")
	if !tasks.ValidID(id) {
		httpx.Fail(w, 404, "任务不存在")
		return tasks.Task{}, false
	}
	t, err := s.Store.Get(r.Context(), id)
	if errors.Is(err, redis.Nil) || (err == nil && (t.Owner != owner || t.Status == "deleting")) {
		httpx.Fail(w, 404, "任务不存在")
		return t, false
	}
	if err != nil {
		httpx.Fail(w, 503, "任务服务暂不可用")
		return t, false
	}
	return t, true
}

// Only configured proxy networks can supply the single address overwritten by the frontend.
func (s *Server) clientIP(r *http.Request) string {
	ip, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		ip = r.RemoteAddr
	}
	for _, network := range s.Config.TrustedProxyCIDRs {
		if network.Contains(net.ParseIP(ip)) {
			if forwarded := net.ParseIP(r.Header.Get("X-Forwarded-For")); forwarded != nil {
				return forwarded.String()
			}
		}
	}
	return ip
}

// Also expire the root-path cookie issued before Profile moved to its own port.
// Redis remains authoritative for the lifetime of a restored session.
func (s *Server) sessionCookie(w http.ResponseWriter, value string, age int) {
	c := http.Cookie{Name: "t2i_session", Value: value, Path: "/api/", MaxAge: age,
		HttpOnly: true, SameSite: http.SameSiteLaxMode, Secure: s.Config.SecureCookie}
	http.SetCookie(w, &c)
	c.Path, c.Value, c.MaxAge = "/", "", -1
	http.SetCookie(w, &c)
}

func (s *Server) login(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Username string `json:"username"`
		Password string `json:"password"`
	}
	if !httpx.Decode(w, r, &body) {
		return
	}
	ip := s.clientIP(r)
	limit := redis.NewScript(`local n=redis.call('INCR',KEYS[1]);if n==1 then redis.call('PEXPIRE',KEYS[1],60000) end;return n`)
	n, err := limit.Run(r.Context(), s.Store.DB, []string{"login-attempt:" + ip}).Int()
	if err != nil {
		httpx.Fail(w, 503, "登录服务暂不可用")
		return
	}
	if n > 20 {
		httpx.Fail(w, 429, "尝试过于频繁")
		return
	}
	if !httpx.Equal(body.Username, s.Config.Username) || !httpx.Equal(body.Password, s.Config.Password) {
		httpx.Fail(w, 401, "用户名或密码不正确")
		return
	}
	token := tasks.ID() + tasks.ID()
	if err = s.Store.DB.Set(r.Context(), httpx.SessionKey(token), body.Username, 24*time.Hour).Err(); err != nil {
		httpx.Fail(w, 503, "登录服务暂不可用")
		return
	}
	s.sessionCookie(w, token, 86400)
	httpx.JSON(w, 200, map[string]string{"username": body.Username})
}
func (s *Server) logout(w http.ResponseWriter, r *http.Request) {
	if c, err := r.Cookie("t2i_session"); err == nil {
		if err = s.Store.DB.Del(r.Context(), httpx.SessionKey(c.Value)).Err(); err != nil {
			httpx.Fail(w, 503, "会话服务暂不可用")
			return
		}
	}
	s.sessionCookie(w, "", -1)
	w.WriteHeader(204)
}
func (s *Server) Routes() http.Handler {
	mux := http.NewServeMux()
	route := func(pattern string, fn http.HandlerFunc) { mux.HandleFunc(pattern, fn) }
	route("GET /healthz", func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) })
	route("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), time.Second)
		defer cancel()
		if s.Store.DB.Ping(ctx).Err() != nil {
			httpx.Fail(w, 503, "storage unavailable")
			return
		}
		w.WriteHeader(204)
	})
	route("POST /api/login", s.login)
	route("POST /api/logout", s.logout)
	route("GET /api/me", func(w http.ResponseWriter, r *http.Request) {
		if u, ok := s.owner(w, r); ok {
			c, _ := r.Cookie("t2i_session") // validated by owner
			s.sessionCookie(w, c.Value, 86400)
			httpx.JSON(w, 200, map[string]string{"username": u})
		}
	})
	route("POST /api/tasks", s.create)
	route("GET /api/tasks", s.history)
	route("GET /api/tasks/{id}", s.get)
	route("DELETE /api/tasks/{id}", s.remove)
	route("POST /api/tasks/delete", s.removeMany)
	route("GET /api/tasks/{id}/image", s.image)
	route("PUT /internal/tasks/{id}/image", s.upload)
	return httpx.Observe(mux, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("X-Frame-Options", "DENY")
		defer func() {
			if p := recover(); p != nil {
				slog.ErrorContext(r.Context(), "request failed", "error.type", "panic")
				httpx.Fail(w, 500, "服务暂不可用")
			}
		}()
		if r.Method != "GET" && r.Method != "HEAD" {
			if origin := r.Header.Get("Origin"); origin != "" && origin != s.Config.PublicOrigin {
				httpx.Fail(w, 403, "cross-origin request denied")
				return
			}
		}
		mux.ServeHTTP(w, r)
	}))
}

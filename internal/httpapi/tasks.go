package httpapi

import (
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"strings"
	"t2i/internal/httpx"
	"unicode/utf8"

	"t2i/internal/tasks"
)

func (s *Server) create(w http.ResponseWriter, r *http.Request) {
	owner, ok := s.owner(w, r)
	if !ok {
		return
	}
	var body struct {
		Prompt  string `json:"prompt"`
		Profile bool   `json:"profile"`
	}
	if !httpx.Decode(w, r, &body) {
		return
	}
	body.Prompt = strings.TrimSpace(body.Prompt)
	n := utf8.RuneCountInString(body.Prompt)
	if n < 3 || n > 500 {
		httpx.Fail(w, 400, "请填写 3–500 字的图片描述")
		return
	}
	t, err := s.Store.CreateWithProfile(r.Context(), owner, body.Prompt, body.Profile)
	if errors.Is(err, tasks.ErrLimited) {
		httpx.Fail(w, 429, "未完成任务数量已达上限")
		return
	}
	if err != nil {
		httpx.Fail(w, 503, "提交结果暂无法确认，请先刷新历史记录，勿直接重复提交")
		return
	}
	slog.InfoContext(r.Context(), "task published", "task_id", t.ID, "group_id", t.Group)
	httpx.JSON(w, 202, t)
}
func (s *Server) get(w http.ResponseWriter, r *http.Request) {
	if t, ok := s.task(w, r); ok {
		httpx.JSON(w, 200, struct {
			tasks.Task
			ProfileError    string          `json:"profile_error,omitempty"`
			ProfileMetadata json.RawMessage `json:"profile_metadata,omitempty"`
		}{t, t.ProfileError, t.ProfileMetadata})
	}
}
func (s *Server) history(w http.ResponseWriter, r *http.Request) {
	owner, ok := s.owner(w, r)
	if !ok {
		return
	}
	out, err := s.Store.History(r.Context(), owner)
	if err != nil {
		httpx.Fail(w, 503, "任务服务暂不可用")
		return
	}
	httpx.JSON(w, 200, out)
}
func (s *Server) remove(w http.ResponseWriter, r *http.Request) {
	owner, ok := s.owner(w, r)
	if !ok {
		return
	}
	id := r.PathValue("id")
	if !tasks.ValidID(id) {
		httpx.Fail(w, 404, "任务不存在")
		return
	}
	code, err := s.Store.Delete(r.Context(), id, owner)
	if err != nil {
		httpx.Fail(w, 503, "删除请求未保存，请重试")
		return
	}
	if code != 202 {
		httpx.Fail(w, code, "任务不存在或正在执行")
		return
	}
	w.WriteHeader(202)
}
func (s *Server) removeMany(w http.ResponseWriter, r *http.Request) {
	owner, ok := s.owner(w, r)
	if !ok {
		return
	}
	var body struct {
		IDs []string `json:"task_ids"`
	}
	if !httpx.Decode(w, r, &body) {
		return
	}
	if len(body.IDs) == 0 || len(body.IDs) > 100 {
		httpx.Fail(w, 400, "请选择 1–100 个任务")
		return
	}
	accepted := []string{}
	failed := []map[string]any{}
	seen := map[string]bool{}
	for _, id := range body.IDs {
		if seen[id] {
			continue
		}
		seen[id] = true
		code := 400
		if tasks.ValidID(id) {
			var err error
			code, err = s.Store.Delete(r.Context(), id, owner)
			if err != nil {
				code = 503
			}
		}
		if code == 202 {
			accepted = append(accepted, id)
		} else {
			failed = append(failed, map[string]any{"task_id": id, "status": code})
		}
	}
	httpx.JSON(w, 200, map[string]any{"accepted": accepted, "failed": failed})
}

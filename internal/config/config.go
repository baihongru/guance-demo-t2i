package config

import (
	"fmt"
	"net"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
)

type Config struct {
	Listen, RedisURL, DataDir, Username, Password, WorkerToken, PublicOrigin string
	Groups                                                                   []string
	TrustedProxyCIDRs                                                        []*net.IPNet
	QueueTimeout, Retention, CleanupInterval                                 time.Duration
	MaxActive                                                                int
	SecureCookie                                                             bool
}

var groupName = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)

func ValidGroup(group string) bool { return groupName.MatchString(group) }

func Env(name, fallback string) string {
	if s := os.Getenv(name); s != "" {
		return s
	}
	return fallback
}

func Load() (Config, error) {
	c := Config{Listen: Env("LISTEN_ADDR", ":8080"), RedisURL: Env("REDIS_URL", "redis://localhost:6379/0"), DataDir: Env("DATA_DIR", "./artifacts"), Username: Env("APP_USERNAME", "demo"), Password: os.Getenv("APP_PASSWORD"), WorkerToken: os.Getenv("WORKER_TOKEN"), PublicOrigin: Env("PUBLIC_ORIGIN", "http://localhost:8080"), Groups: strings.Split(Env("WORKER_GROUPS", "group-a,group-b"), ","), QueueTimeout: 30 * time.Minute, Retention: 7 * 24 * time.Hour, CleanupInterval: 5 * time.Second, MaxActive: 8}
	if c.Password == "" || c.WorkerToken == "" {
		return c, fmt.Errorf("APP_PASSWORD and WORKER_TOKEN are required")
	}
	u, err := url.Parse(c.PublicOrigin)
	if err != nil || u.Host == "" || (u.Scheme != "http" && u.Scheme != "https") || u.Path != "" || u.RawQuery != "" || u.Fragment != "" || u.User != nil {
		return c, fmt.Errorf("PUBLIC_ORIGIN must be an HTTP(S) origin")
	}
	for _, cidr := range strings.Split(os.Getenv("TRUSTED_PROXY_CIDRS"), ",") {
		if cidr == "" {
			continue
		}
		_, network, err := net.ParseCIDR(cidr)
		if err != nil {
			return c, fmt.Errorf("invalid TRUSTED_PROXY_CIDRS")
		}
		c.TrustedProxyCIDRs = append(c.TrustedProxyCIDRs, network)
	}
	c.SecureCookie = u.Scheme == "https"
	seen := map[string]bool{}
	for _, group := range c.Groups {
		if !ValidGroup(group) || seen[group] {
			return c, fmt.Errorf("invalid WORKER_GROUPS")
		}
		seen[group] = true
	}
	for key, dst := range map[string]*time.Duration{"QUEUE_TIMEOUT": &c.QueueTimeout, "TASK_RETENTION": &c.Retention, "CLEANUP_INTERVAL": &c.CleanupInterval} {
		if value, set := os.LookupEnv(key); set {
			d, e := time.ParseDuration(value)
			if e != nil || d < time.Millisecond || d%time.Millisecond != 0 {
				return c, fmt.Errorf("invalid %s", key)
			}
			*dst = d
		}
	}
	if value := os.Getenv("MAX_ACTIVE_TASKS"); value != "" {
		n, e := strconv.Atoi(value)
		if e != nil || n < 1 {
			return c, fmt.Errorf("invalid MAX_ACTIVE_TASKS")
		}
		c.MaxActive = n
	}
	return c, nil
}

// InputError carries only a fixed field name and validation rule.
type InputError struct{ Reason string }

func (e InputError) Error() string { return e.Reason }

func StartupReason(err error) string {
	if input, ok := err.(InputError); ok {
		return input.Reason
	}
	return "service initialization or execution failed"
}

type Profile struct {
	RedisURL, Directory, WorkerToken, ReadToken, Assets, Listen string
}

func LoadProfile() (Profile, error) {
	c := Profile{RedisURL: Env("REDIS_URL", "redis://localhost:6379/0"), Directory: Env("DATA_DIR", "./profiles"),
		WorkerToken: os.Getenv("WORKER_TOKEN"), ReadToken: os.Getenv("PROFILE_READ_TOKEN"),
		Assets: Env("PERFETTO_DIR", "/opt/perfetto"), Listen: Env("LISTEN_ADDR", ":8081")}
	if c.WorkerToken == "" {
		return c, InputError{Reason: "WORKER_TOKEN is required"}
	}
	if len(c.ReadToken) < 24 || c.WorkerToken == c.ReadToken {
		return c, InputError{Reason: "PROFILE_READ_TOKEN must be distinct from WORKER_TOKEN and at least 24 bytes"}
	}
	return c, nil
}

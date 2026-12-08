package config

import (
	"encoding/json"
	"os"
	"testing"
)

func TestGroupNames(t *testing.T) {
	for _, name := range []string{"active", "expiry", "cleanup", "dead", "a", "group-b"} {
		if !ValidGroup(name) {
			t.Fatal(name)
		}
	}
	for _, name := range []string{"", "-a", "a-", "a:b", "A", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"} {
		if ValidGroup(name) {
			t.Fatal(name)
		}
	}
}

func TestBusinessConfigIndependentOfProfileOrigin(t *testing.T) {
	for _, name := range []string{"PUBLIC_ORIGIN", "WORKER_GROUPS", "TRUSTED_PROXY_CIDRS", "MAX_ACTIVE_TASKS"} {
		t.Setenv(name, "")
	}
	t.Setenv("APP_PASSWORD", "test")
	t.Setenv("WORKER_TOKEN", "test")
	t.Setenv("PROFILE_URL", "http://invalid:port")
	if _, err := Load(); err != nil {
		t.Fatal(err)
	}
}

func TestDeploymentDurations(t *testing.T) {
	raw, err := os.ReadFile("testdata/durations.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Value string
		Valid bool
	}
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	t.Setenv("APP_PASSWORD", "fixture")
	t.Setenv("WORKER_TOKEN", "fixture")
	for _, c := range cases {
		t.Setenv("QUEUE_TIMEOUT", c.Value)
		if _, err := Load(); (err == nil) != c.Valid {
			t.Errorf("duration %q: %v", c.Value, err)
		}
	}
}

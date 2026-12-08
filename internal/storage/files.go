package storage

import (
	"fmt"
	"os"
	"path/filepath"
	"sync"

	"t2i/internal/tasks"
)

// Files is owned by one API process. Upload staging never holds a task lock.
type Files struct {
	Root  string
	mu    sync.Mutex
	locks map[string]*entry
}
type entry struct {
	mu   sync.Mutex
	refs int
}

func New(root string) (*Files, error) {
	if err := os.MkdirAll(filepath.Join(root, "staging"), 0750); err != nil {
		return nil, err
	}
	return &Files{Root: root, locks: map[string]*entry{}}, nil
}
func (f *Files) Lock(id string) func() {
	f.mu.Lock()
	e := f.locks[id]
	if e == nil {
		e = &entry{}
		f.locks[id] = e
	}
	e.refs++
	f.mu.Unlock()
	e.mu.Lock()
	return func() {
		e.mu.Unlock()
		f.mu.Lock()
		defer f.mu.Unlock()
		e.refs--
		if e.refs == 0 {
			delete(f.locks, id)
		}
	}
}
func (f *Files) Path(id string) string { return filepath.Join(f.Root, id, "image.png") }
func (f *Files) Remove(id string) error {
	if !tasks.ValidID(id) {
		return fmt.Errorf("invalid task id")
	}
	return os.RemoveAll(filepath.Join(f.Root, id))
}
func (f *Files) Commit(id, temp string) error {
	if !tasks.ValidID(id) {
		return fmt.Errorf("invalid task id")
	}
	path := f.Path(id)
	if err := os.MkdirAll(filepath.Dir(path), 0750); err != nil {
		return err
	}
	return os.Rename(temp, path)
}

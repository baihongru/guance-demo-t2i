package profiles

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"encoding/json"
	"errors"
	"io"
)

const (
	maxMetadata  = 16 << 10
	maxJSONValue = 1 << 20
	// Bound decoder read-ahead separately from the exact encoded value length.
	readWindow = maxJSONValue + 512
)

var invalidProfile = errors.New("invalid or oversized CPU Profile")

type profile struct {
	TaskID   string `json:"task_id"`
	Group    string `json:"group_id"`
	Worker   string `json:"worker_id"`
	Instance string `json:"service.instance.id"`
	Trace    string `json:"trace_id"`
	Span     string `json:"pipeline_span_id"`
	Steps    int    `json:"steps"`
}

// inspect validates the complete Chrome trace without retaining its event array.
func inspect(input io.Reader) (profile, json.RawMessage, error) {
	var metadata profile
	var raw json.RawMessage
	source := bufio.NewReader(input)
	zipped, err := gzip.NewReader(source)
	if err != nil {
		return metadata, nil, err
	}
	defer zipped.Close()
	zipped.Multistream(false)
	limited := &io.LimitedReader{R: zipped, N: maxRaw + 1}
	window := &io.LimitedReader{R: limited, N: maxMetadata}
	decoder := json.NewDecoder(window)
	if !tokenIs(decoder, json.Delim('{')) || !tokenIs(decoder, "t2i") ||
		decoder.Decode(&raw) != nil || json.Unmarshal(raw, &metadata) != nil {
		return metadata, nil, invalidProfile
	}

	eventsSeen := false
	var other json.RawMessage
	window.N = readWindow
	for decoder.More() {
		key, err := decoder.Token()
		if err != nil || key == "t2i" {
			return metadata, nil, invalidProfile
		}
		if key == "traceEvents" {
			if eventsSeen || !cpuEvents(decoder, window) {
				return metadata, nil, invalidProfile
			}
			eventsSeen = true
		} else if decoder.Decode(&other) != nil || len(other) > maxJSONValue {
			return metadata, nil, invalidProfile
		}
		window.N = readWindow
	}
	if !eventsSeen || !tokenIs(decoder, json.Delim('}')) {
		return metadata, nil, invalidProfile
	}
	if !endOfTrace(io.MultiReader(decoder.Buffered(), limited)) || limited.N == 0 {
		return metadata, nil, invalidProfile
	}
	if _, err := source.Peek(1); err != io.EOF {
		return metadata, nil, invalidProfile
	}
	return metadata, raw, nil
}

func endOfTrace(reader io.Reader) bool {
	var chunk [4096]byte
	for {
		n, err := reader.Read(chunk[:])
		if len(bytes.Trim(chunk[:n], " \t\r\n")) != 0 {
			return false
		}
		if err != nil {
			return err == io.EOF
		}
	}
}

func tokenIs(decoder *json.Decoder, want json.Token) bool {
	got, err := decoder.Token()
	return err == nil && got == want
}

func cpuEvents(decoder *json.Decoder, window *io.LimitedReader) bool {
	if !tokenIs(decoder, json.Delim('[')) {
		return false
	}
	found := false
	window.N = readWindow
	var raw json.RawMessage
	for decoder.More() {
		var event *struct {
			Category string   `json:"cat"`
			Phase    string   `json:"ph"`
			Name     string   `json:"name"`
			Time     *float64 `json:"ts"`
			Duration *float64 `json:"dur"`
		}
		if decoder.Decode(&raw) != nil || len(raw) > maxJSONValue || json.Unmarshal(raw, &event) != nil || event == nil {
			return false
		}
		if event.Category == "cpu_op" && event.Phase == "X" && event.Name != "" &&
			event.Time != nil && event.Duration != nil && *event.Duration >= 0 {
			found = true
		}
		window.N = readWindow
	}
	return tokenIs(decoder, json.Delim(']')) && found
}

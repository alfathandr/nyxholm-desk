package sshx

import (
	"bytes"
	"encoding/json"
	"time"
)

// maxRecordingBytes caps one recording in memory (SSH-72); longer sessions stop recording but continue.
const maxRecordingBytes = 32 << 20

// recording builds an asciicast v2 stream of the output only (input is never recorded: it carries passwords).
type recording struct {
	buf       bytes.Buffer
	truncated bool
}

func newRecording(cols, rows int, term string, start time.Time) *recording {
	r := &recording{}
	hdr, _ := json.Marshal(struct {
		Version   int               `json:"version"`
		Width     int               `json:"width"`
		Height    int               `json:"height"`
		Timestamp int64             `json:"timestamp"`
		Env       map[string]string `json:"env"`
	}{2, cols, rows, start.Unix(), map[string]string{"TERM": term}})
	r.buf.Write(hdr)
	r.buf.WriteByte('\n')
	return r
}

func (r *recording) output(at time.Duration, data []byte) {
	if r.truncated {
		return
	}
	if r.buf.Len() > maxRecordingBytes {
		r.truncated = true
		return
	}
	line, _ := json.Marshal([]any{at.Seconds(), "o", string(bytes.ToValidUTF8(data, []byte("�")))})
	r.buf.Write(line)
	r.buf.WriteByte('\n')
}

func (r *recording) bytes() []byte { return r.buf.Bytes() }

package hermesx

import (
	"encoding/json"
	"fmt"
	"testing"
)

func TestParseModelListKeepsEveryModel(t *testing.T) {
	var provs []map[string]any
	for p := 0; p < 4; p++ {
		var models []map[string]any
		for m := 0; m < 10; m++ {
			models = append(models, map[string]any{"id": fmt.Sprintf("model-%d-%d", p, m)})
		}
		provs = append(provs, map[string]any{"slug": fmt.Sprintf("prov%d", p), "label": fmt.Sprintf("Prov %d", p), "authenticated": p%2 == 0, "models": models})
	}
	body, _ := json.Marshal(map[string]any{"providers": provs})
	got := ParseModelList(body)
	if len(got) != 40 {
		t.Fatalf("expected 40 models, got %d", len(got))
	}
	if got[39].ID != "model-3-9" || got[39].ProviderLabel != "Prov 3" {
		t.Fatalf("unexpected last entry: %+v", got[39])
	}
}

func TestParseModelListMergesV1AndDedupes(t *testing.T) {
	opts := []byte(`{"providers":[{"slug":"a","models":["x","x",{"id":"y"}],"curated_models":["z"]}]}`)
	v1 := []byte(`{"data":[{"id":"y"},{"id":"only-v1"},{"id":"  "}]}`)
	got := ParseModelList(mergeV1Models(opts, v1))
	ids := []string{}
	for _, e := range got {
		ids = append(ids, e.Provider+"/"+e.ID)
	}
	want := []string{"a/x", "a/y", "a/z", "/only-v1"}
	if fmt.Sprint(ids) != fmt.Sprint(want) {
		t.Fatalf("got %v want %v", ids, want)
	}
	if got := ParseModelList([]byte(`{"data":[{"id":"hermes-agent"}]}`)); len(got) != 1 || got[0].ProviderLabel != "Hermes" {
		t.Fatalf("plain v1: %+v", got)
	}
	if mergeV1Models(opts, []byte(`not json`)) == nil {
		t.Fatal("merge must keep the options body when v1 is invalid")
	}
}

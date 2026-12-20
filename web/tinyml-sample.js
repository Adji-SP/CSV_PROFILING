/* Browser-only fixture for previewing the existing report view. */
window.tinymlSample = (() => {
  const id = "sample-enose";
  const stamp = "2026-01-01T00:00:00Z";
  const labels = ["Clean Air", "Ethylene", "Ethylene + CO"];
  const actual = [0, 0, 1, 1, 2, 2];
  const predicted = [0, 0, 1, 2, 2, 2];
  const timings = [2200, 2100, 2450, 2400, 2250, 2100];
  const confidence = [.98, .96, .89, .55, .92, .94];
  const mean = values => values.reduce((a, b) => a + b, 0) / values.length;
  const rows = actual.map((label, i) => ({
    sample_id: String(i + 1), server_timestamp: new Date(Date.parse(stamp) + i * 250).toISOString(),
    actual_class: labels[label], predicted_class: labels[predicted[i]], correct: label === predicted[i],
    confidence: confidence[i], inference_us: timings[i], free_heap_bytes: 154000 - i * 20
  }));
  const model = {name: "E-nose classifier (example)", version: "demo"};
  const accuracy = rows.filter(r => r.correct).length / rows.length;
  const run = {id, run_id: id, run_name: "Example report · E-nose replay", device_id: "Synthetic device",
    mode: "demo", status: "completed", samples: rows.length, accuracy, model,
    mean_confidence: mean(confidence), mean_inference_ms: mean(timings) / 1000, duration_seconds: 1.25};
  const matrix = labels.map((a) => labels.map(b => rows.filter(r => r.actual_class === a && r.predicted_class === b).length));
  const report = {generated_at: stamp, run, model, device: {source: "Synthetic example"},
    classification: {samples: rows.length, accuracy},
    class_metrics: labels.map((label, i) => {
      const support = matrix[i].reduce((a,b) => a + b, 0);
      const precision = matrix[i][i] / matrix.reduce((a, row) => a + row[i], 0);
      const recall = matrix[i][i] / support;
      return {class: label, support, precision, recall, f1: 2 * precision * recall / (precision + recall)};
    }),
    confusion_matrix: {labels, matrix},
    embedded: {inference_ms: {mean: run.mean_inference_ms, min: Math.min(...timings)/1000, max: Math.max(...timings)/1000}},
    analysis: ["Synthetic example. No hardware measurements.", "One Ethylene sample was classified as Ethylene + CO."],
    other: {synthetic: true}};

  return {id, request(url) {
    const {pathname, searchParams: q} = new URL(url, location.origin);
    const view = pathname.slice(("/runs/" + id).length);
    if (view === "/report/json") return new Response(JSON.stringify(report, null, 2));
    if (view === "/results.csv") {
      const lines = rows.map(r => [r.sample_id,r.actual_class,r.predicted_class,r.confidence,r.inference_us/1000,true].join(","));
      return new Response(["sample_id,actual,predicted,confidence,inference_ms,synthetic", ...lines].join("\r\n"));
    }
    if (view === "/report" || view === "/metrics") return report;
    if (view === "/snapshots" || view === "/events") return {items: []};
    if (view === "/results") {
      const search = (q.get("search") || "").toLowerCase();
      const items = rows.filter(r =>
        [r.sample_id,r.actual_class,r.predicted_class].some(v => v.toLowerCase().includes(search)) &&
        (!q.get("actual_class") || q.get("actual_class") === r.actual_class) &&
        (!q.get("predicted_class") || q.get("predicted_class") === r.predicted_class) &&
        (!q.get("correct") || q.get("correct") === String(r.correct)) &&
        r.confidence >= Number(q.get("min_confidence") || 0) &&
        r.confidence <= Number(q.get("max_confidence") || 1)
      );
      const field = {confidence:"confidence", inference_us:"inference_us"}[q.get("sort")] || "sample_id";
      items.sort((a,b) => (Number(a[field])-Number(b[field])) * (q.get("order") === "asc" ? 1 : -1));
      return {items, total: items.length};
    }
    return run;
  }};
})();

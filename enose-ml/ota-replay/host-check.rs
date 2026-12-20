#[path = "src/kernel.rs"]
mod kernel;

fn main() {
    let args: Vec<_> = std::env::args().collect();
    let source = std::path::Path::new(&args[1]);
    let samples = std::fs::read(source.join("samples.bin")).unwrap();
    let weights = std::fs::read(source.join("weights.bin")).unwrap();
    let scaling = std::fs::read(source.join("scaling.bin")).unwrap();
    let metadata = std::fs::read_to_string(source.join("metadata.txt")).unwrap();
    let mut workspace = kernel::Workspace::new();
    for sample in samples.chunks_exact(kernel::SAMPLE_BYTES) {
        let output = workspace.infer(sample, &scaling, &weights, metadata.lines().nth(1) == Some("int8-weights"));
        println!("{},{},{},{}", output[0], output[1], output[2], output[3]);
    }
}

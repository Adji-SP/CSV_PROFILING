pub const STEPS: usize = 63;
pub const CHANNELS: usize = 16;
pub const SAMPLE_BYTES: usize = (STEPS * CHANNELS + 2) * 4;

pub fn f32_at(bytes: &[u8], index: usize) -> f32 {
    f32::from_le_bytes(bytes[index * 4..index * 4 + 4].try_into().unwrap())
}

struct Layers<'a> {
    bytes: &'a [u8],
    int8: bool,
}

impl<'a> Layers<'a> {
    fn next(&mut self, outputs: usize, width: usize) -> Layer<'a> {
        let (bias, tail) = self.bytes.split_at(outputs * 4);
        let (scale, tail) = tail.split_at(if self.int8 { outputs * 4 } else { 0 });
        let (weights, tail) = tail.split_at(outputs * width * if self.int8 { 1 } else { 4 });
        self.bytes = tail;
        Layer { bias, scale, weights, width }
    }
}

struct Layer<'a> {
    bias: &'a [u8],
    scale: &'a [u8],
    weights: &'a [u8],
    width: usize,
}

impl Layer<'_> {
    fn eval(&self, output: usize, features: impl Iterator<Item = f32>) -> f32 {
        let offset = output * self.width;
        let sum: f32 = if self.scale.is_empty() {
            features.enumerate().map(|(i, x)| x * f32_at(self.weights, offset + i)).sum()
        } else {
            features.enumerate().map(|(i, x)| x * self.weights[offset + i] as i8 as f32).sum::<f32>()
                * f32_at(self.scale, output)
        };
        sum + f32_at(self.bias, output)
    }
}

#[derive(Default)]
pub struct Workspace {
    a: Vec<f32>,
    b: Vec<f32>,
}

impl Workspace {
    pub fn new() -> Self {
        Self { a: vec![0.; STEPS * 24], b: vec![0.; STEPS * 24] }
    }

    pub fn infer(&mut self, sample: &[u8], scaling: &[u8], weights: &[u8], int8: bool) -> [f32; 4] {
        let mut layers = Layers { bytes: weights, int8 };
        let first = layers.next(24, 16);
        for t in 0..STEPS {
            let input: [f32; 16] = std::array::from_fn(|c|
                (f32_at(sample, t * 16 + c) - f32_at(scaling, c)) / f32_at(scaling, 16 + c));
            for o in 0..24 {
                self.a[t * 24 + o] = first.eval(o, input.iter().copied());
            }
        }
        for dilation in [1, 2, 4, 8, 16] {
            let conv = layers.next(24, 72);
            for t in 0..STEPS {
                for o in 0..24 {
                    let input = (0..72).map(|i| {
                        let lag = (2 - i % 3) * dilation;
                        t.checked_sub(lag).map_or(0., |s| self.a[s * 24 + i / 3])
                    });
                    self.b[t * 24 + o] = (conv.eval(o, input) + self.a[t * 24 + o]).max(0.);
                }
            }
            std::mem::swap(&mut self.a, &mut self.b);
        }
        let dense = layers.next(32, 24);
        let hidden: [f32; 32] = std::array::from_fn(|o|
            dense.eval(o, self.a[(STEPS-1)*24..].iter().copied()).max(0.));
        let head = layers.next(4, 32);
        let mut result = std::array::from_fn(|o| head.eval(o, hidden.iter().copied()));
        for i in 0..2 {
            result[i] = (result[i] * f32_at(scaling, 32 + i)).max(0.);
        }
        result
    }
}

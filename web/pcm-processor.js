class ErgonPCM extends AudioWorkletProcessor {
  constructor() {
    super();
    this.buffer = new Float32Array(2048);
    this.offset = 0;
    this.port.onmessage = () => this.flush();
  }

  flush() {
    if (!this.offset) return;
    const data = this.buffer.slice(0, this.offset);
    this.port.postMessage(data, [data.buffer]);
    this.offset = 0;
  }

  process(inputs) {
    const samples = inputs[0]?.[0];
    if (!samples) return true;
    for (const value of samples) {
      this.buffer[this.offset++] = value;
      if (this.offset === this.buffer.length) this.flush();
    }
    return true;
  }
}

registerProcessor("ergon-pcm", ErgonPCM);

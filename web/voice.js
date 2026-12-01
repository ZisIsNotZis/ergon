"use strict";

function pcmWave(frames, count, rate) {
  const wav = new ArrayBuffer(44 + count * 2);
  const head = new DataView(wav);
  for (const [offset, value] of [[0,"RIFF"],[8,"WAVE"],[12,"fmt "],[36,"data"]]) {
    for (let i = 0; i < value.length; i++) head.setUint8(offset + i, value.charCodeAt(i));
  }
  head.setUint32(4,36+count*2,true);
  head.setUint32(16,16,true);
  head.setUint16(20,1,true);
  head.setUint16(22,1,true);
  head.setUint32(24,rate,true);
  head.setUint32(28,rate*2,true);
  head.setUint16(32,2,true);
  head.setUint16(34,16,true);
  head.setUint32(40,count*2,true);
  let i = 44;
  for (const frame of frames) for (const sample of frame) {
    head.setInt16(i,Math.round(Math.max(-1,Math.min(1,sample))*32767),true);
    i += 2;
  }
  return wav;
}

async function recordVoice({onText, onError, onStop}, stillHeld) {
  if (!navigator.mediaDevices?.getUserMedia || !window.AudioContext)
    throw Error("Open Ergon locally or over HTTPS to record audio.");
  const input = await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true}});
  const closeInput = () => input.getTracks().forEach(track => track.stop());
  if (!stillHeld()) { closeInput(); return null; }
  let audio;
  let node;
  try {
    audio = new AudioContext({sampleRate:16000});
    await audio.audioWorklet.addModule("/pcm-processor.js");
    if (!stillHeld()) { closeInput(); await audio.close(); return null; }
    node = new AudioWorkletNode(audio,"ergon-pcm");
    const mute = audio.createGain();
    mute.gain.value = 0;
    audio.createMediaStreamSource(input).connect(node).connect(mute).connect(audio.destination);
    await audio.resume();
  } catch (error) {
    closeInput();
    if (audio) await audio.close();
    throw error;
  }
  const rate = audio.sampleRate;
  const frames = [];
  let count = 0, stopped = false;
  node.port.onmessage = ({data}) => { frames.push(data); count += data.length; };

  function stop() {
    if (stopped) return;
    stopped = true;
    clearTimeout(cap);
    closeInput();
    node.port.postMessage("flush");
    setTimeout(async () => {
      try {
        await audio.close();
        if (count < rate * .22) return;
        const wav = pcmWave(frames,count,rate);
        const response = await fetch("/api/transcribe",{
          method:"POST",headers:{"Content-Type":"audio/wav"},body:wav,
        });
        const output = await response.json();
        if (!response.ok) throw Error(output.error || "Transcription failed.");
        if (output.text?.trim()) onText(output.text.trim());
      } catch (error) {
        onError(error);
      } finally {
        onStop();
      }
    },100);
  }

  const cap = setTimeout(stop,Math.min(115000,Math.floor(8*1024*1024/rate/2)*1000-1000));
  return stop;
}

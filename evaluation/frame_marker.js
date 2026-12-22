const fs = require('node:fs');
const path = require('node:path');
const { PNG } = require('/Applications/ChatGPT.app/Contents/Resources/cua_node/lib/node_modules/pngjs');

function color(data, offset) {
  const [red, green, blue] = [data[offset], data[offset + 1], data[offset + 2]];
  if (blue < 200) return undefined;
  if (red > 200 && red - green > 90) return 1;
  if (green > 200 && green - red > 90) return 0;
  return undefined;
}

function marker(frame) {
  for (let y = 0; y < Math.min(180, frame.height); y++) {
    const start = y * frame.width * 4;
    let left = 0;
    while (left < Math.min(270, frame.width)) {
      if (color(frame.data, start + left * 4) === undefined) {
        left++;
        continue;
      }
      let right = left;
      while (right < frame.width && color(frame.data, start + right * 4) !== undefined) right++;
      const length = right - left;
      if (Math.abs(length - 96) <= 4 || Math.abs(length - 192) <= 4) {
        let number = 0;
        for (let bit = 0; bit < 8; bit++) {
          const center = left + Math.floor(length * (bit + 0.5) / 8);
          number |= color(frame.data, start + center * 4) << bit;
        }
        if (number) return number;
      }
      left = right;
    }
  }
  return undefined;
}

const directory = process.argv[2];
const first = new Map();
for (const line of fs.readFileSync(path.join(directory, 'frames.jsonl'), 'utf8').trim().split('\n')) {
  const frame = JSON.parse(line);
  const number = marker(PNG.sync.read(fs.readFileSync(path.join(directory, frame.file))));
  if (number && !first.has(number)) first.set(number, frame.display_host_ns);
}
console.log(JSON.stringify(Object.fromEntries(first)));

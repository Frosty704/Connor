// Generates the pixel-art Connor icons into app/assets (no dependencies).
//   node app/dev/make-icons.js
// A 16x16 hand-drawn sprite is scaled with nearest-neighbour to 16/32/48/256 px.
'use strict';
const fs = require('fs');
const path = require('path');
const zlib = require('zlib');

// Palette: . transparent, K outline, D dark panel, M mid green, G phosphor, L light, W highlight
const PAL = {
  '.': [0, 0, 0, 0],
  K: [7, 10, 7, 255],
  D: [26, 34, 25, 255],
  B: [47, 90, 42, 255],
  M: [94, 143, 78, 255],
  G: [143, 201, 122, 255],
  L: [185, 214, 173, 255],
  W: [61, 77, 58, 255],
};

// A little CRT terminal with a phosphor "C" and a sound wave.
const SPRITE = [
  '................',
  '.KKKKKKKKKKKKKK.',
  '.KWWWWWWWWWWWWK.',
  '.KWDDDDDDDDDDBK.',
  '.KWDDGGGGDDDDBK.',
  '.KWDGGDDDGDDDBK.',
  '.KWDGDDDDDGDDBK.',
  '.KWDGDDDDDGDDBK.',
  '.KWDGDDDDDGDDBK.',
  '.KWDGGDDDGDDDBK.',
  '.KWDDGGGGDDDDBK.',
  '.KWBBBBBBBBBBBK.',
  '.KKKKKKKKKKKKKK.',
  '......KMMK......',
  '....KKMMMMKK....',
  '....KKKKKKKK....',
];

function crc32(buf) {
  let c, crc = 0xffffffff;
  for (let n = 0; n < buf.length; n++) {
    c = (crc ^ buf[n]) & 0xff;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    crc = (crc >>> 8) ^ c;
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function chunk(type, data) {
  const len = Buffer.alloc(4); len.writeUInt32BE(data.length);
  const td = Buffer.concat([Buffer.from(type, 'ascii'), data]);
  const crc = Buffer.alloc(4); crc.writeUInt32BE(crc32(td));
  return Buffer.concat([len, td, crc]);
}

function png(size) {
  const scale = size / 16;
  const raw = Buffer.alloc((size * 4 + 1) * size);
  for (let y = 0; y < size; y++) {
    raw[y * (size * 4 + 1)] = 0;
    for (let x = 0; x < size; x++) {
      const ch = SPRITE[Math.floor(y / scale)][Math.floor(x / scale)];
      const [r, g, b, a] = PAL[ch] || PAL['.'];
      const o = y * (size * 4 + 1) + 1 + x * 4;
      raw[o] = r; raw[o + 1] = g; raw[o + 2] = b; raw[o + 3] = a;
    }
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(size, 0); ihdr.writeUInt32BE(size, 4);
  ihdr[8] = 8; ihdr[9] = 6; ihdr[10] = 0; ihdr[11] = 0; ihdr[12] = 0;
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr),
    chunk('IDAT', zlib.deflateSync(raw)),
    chunk('IEND', Buffer.alloc(0)),
  ]);
}

const out = path.join(__dirname, '..', 'assets');
fs.mkdirSync(out, { recursive: true });
for (const s of [16, 32, 48, 256]) {
  fs.writeFileSync(path.join(out, `icon-${s}.png`), png(s));
}
console.log('icons written to', out);

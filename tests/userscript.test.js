// Unit tests for the pure functions of the userscript. Run: node --test tests/*.test.js
const test = require('node:test');
const assert = require('node:assert/strict');
const { extractPlayerResponse, streamSizes, formatBytes } = require('../tubescribe.user.js');

const playerResponse = {
  videoDetails: { videoId: 'aqz-KE-bpKQ', lengthSeconds: '635' },
  streamingData: {
    formats: [{ itag: 18, mimeType: 'video/mp4; codecs="avc1.42001E, mp4a.40.2"', qualityLabel: '360p', contentLength: '1' }],
    adaptiveFormats: [
      { itag: 315, mimeType: 'video/webm; codecs="vp9"', qualityLabel: '2160p60', contentLength: '900000000' },
      { itag: 401, mimeType: 'video/mp4; codecs="av01.0.12M.08"', qualityLabel: '2160p60', contentLength: '700000000' },
      { itag: 299, mimeType: 'video/mp4; codecs="avc1.64002a"', qualityLabel: '1080p60', contentLength: '200000000' },
      { itag: 137, mimeType: 'video/mp4; codecs="avc1.640028"', qualityLabel: '1080p', contentLength: '150000000' },
      { itag: 303, mimeType: 'video/webm; codecs="vp9"', qualityLabel: '1080p60', contentLength: '300000000' },
      { itag: 134, mimeType: 'video/mp4; codecs="avc1.4d401e"', qualityLabel: '360p', bitrate: 8000, approxDurationMs: '635000' },
      { itag: 140, mimeType: 'audio/mp4; codecs="mp4a.40.2"', bitrate: 130000, contentLength: '10000000' },
      { itag: 258, mimeType: 'audio/mp4; codecs="mp4a.40.2"', bitrate: 390000, contentLength: '30000000' },
      { itag: 251, mimeType: 'audio/webm; codecs="opus"', bitrate: 160000, contentLength: '12000000' },
    ],
  },
};
const source = `<script>var ytInitialPlayerResponse = ${JSON.stringify(playerResponse)};var meta = "}{";</script>`;

test('extractPlayerResponse parses the JSON object for the requested video only', () => {
  assert.deepEqual(extractPlayerResponse(source, 'aqz-KE-bpKQ'), playerResponse);
  assert.equal(extractPlayerResponse(source, 'jNQXAC9IVRw'), null);
  assert.equal(extractPlayerResponse('<html></html>', 'aqz-KE-bpKQ'), null);
});

test('extractPlayerResponse copes with braces and escaped quotes inside strings', () => {
  const tricky = { videoDetails: { videoId: 'aqz-KE-bpKQ', title: 'a "}" b {' } };
  assert.deepEqual(extractPlayerResponse(`ytInitialPlayerResponse = ${JSON.stringify(tricky)};`, 'aqz-KE-bpKQ'), tricky);
});

test('streamSizes mirrors the helper choice: H.264 first, best AAC audio added', () => {
  assert.deepEqual(streamSizes(playerResponse), {
    audio: 30000000,
    2160: 930000000, // no H.264 at 2160p: largest other codec
    1080: 230000000, // largest H.264 at 1080p (60 fps)
    360: 30635000, // bitrate * duration when contentLength is missing
  });
});

test('formatBytes uses decimal MB/GB with one decimal like Finder', () => {
  assert.equal(formatBytes(245_349_000), '245.3 MB');
  assert.equal(formatBytes(1_960_000_000), '2.0 GB');
  assert.equal(formatBytes(null), null);
});

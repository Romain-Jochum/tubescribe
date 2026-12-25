// Unit tests for the pure functions of the userscript. Run: node --test tests/*.test.js
const test = require('node:test');
const assert = require('node:assert/strict');
const {
  extractPlayerResponse,
  streamSizes,
  formatBytes,
  parseVideoId,
  parseActiveJob,
  shouldRetryPoll,
} = require('../tubescribe.user.js');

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

test('extractPlayerResponse handles alternate spacing, malformed JSON, and multiple assignments', () => {
  const wrong = { videoDetails: { videoId: 'jNQXAC9IVRw' } };
  const right = { videoDetails: { videoId: 'aqz-KE-bpKQ', title: 'ok' } };
  const html = `<script>var ytInitialPlayerResponse = ${JSON.stringify(wrong)};var ytInitialPlayerResponse=${JSON.stringify(right)};</script>`;
  assert.deepEqual(extractPlayerResponse(html, 'aqz-KE-bpKQ'), right);
  const malformedFirst = `<script>var ytInitialPlayerResponse = {bad json};var ytInitialPlayerResponse=${JSON.stringify(right)};</script>`;
  assert.deepEqual(extractPlayerResponse(malformedFirst, 'aqz-KE-bpKQ'), right);
});

test('streamSizes falls back to muxed formats when a quality is absent from adaptiveFormats', () => {
  const muxedOnly = {
    videoDetails: { videoId: 'aqz-KE-bpKQ', lengthSeconds: '100' },
    streamingData: {
      formats: [{ itag: 18, mimeType: 'video/mp4; codecs="avc1.42001E, mp4a.40.2"', qualityLabel: '360p', contentLength: '5000000' }],
      adaptiveFormats: [{ itag: 140, mimeType: 'audio/mp4; codecs="mp4a.40.2"', contentLength: '1000000' }],
    },
  };
  assert.deepEqual(streamSizes(muxedOnly), {
    audio: 1000000,
    360: 5000000,
  });
});

test('parseVideoId supports /watch and /live and rejects /shorts and invalid ids', () => {
  assert.equal(parseVideoId('/watch', '?v=aqz-KE-bpKQ'), 'aqz-KE-bpKQ');
  assert.equal(parseVideoId('/watch', '?list=PL123&v=jNQXAC9IVRw'), 'jNQXAC9IVRw');
  assert.equal(parseVideoId('/live/aqz-KE-bpKQ', ''), 'aqz-KE-bpKQ');
  assert.equal(parseVideoId('/live/aqz-KE-bpKQ/', '?feature=share'), 'aqz-KE-bpKQ');
  assert.equal(parseVideoId('/shorts/aqz-KE-bpKQ', ''), null);
  assert.equal(parseVideoId('/watch', '?v=short'), null);
  assert.equal(parseVideoId('/', ''), null);
});

test('parseActiveJob accepts { id, videoId } and legacy bare string ids', () => {
  assert.deepEqual(parseActiveJob({ id: 'abc123', videoId: 'aqz-KE-bpKQ' }), {
    id: 'abc123',
    videoId: 'aqz-KE-bpKQ',
  });
  assert.deepEqual(parseActiveJob({ id: 'abc123', videoId: 'bad' }), {
    id: 'abc123',
    videoId: null,
  });
  assert.deepEqual(parseActiveJob('abc123'), { id: 'abc123', videoId: null });
  assert.equal(parseActiveJob(null), null);
  assert.equal(parseActiveJob(''), null);
  assert.equal(parseActiveJob({}), null);
});

test('shouldRetryPoll retries transient errors up to 5 attempts and stops on 404', () => {
  assert.equal(shouldRetryPoll(Object.assign(new Error('timeout'), { transient: true }), 1), true);
  assert.equal(shouldRetryPoll(Object.assign(new Error('server'), { status: 502 }), 4), true);
  assert.equal(shouldRetryPoll(Object.assign(new Error('unreachable'), { status: 0 }), 0), true);
  assert.equal(shouldRetryPoll(Object.assign(new Error('request timeout'), { status: 408 }), 0), true);
  assert.equal(shouldRetryPoll(Object.assign(new Error('rate limit'), { status: 429 }), 0), true);
  assert.equal(shouldRetryPoll(Object.assign(new Error('timeout'), { transient: true }), 5), false);
  assert.equal(shouldRetryPoll(Object.assign(new Error('not found'), { status: 404 }), 0), false);
  assert.equal(shouldRetryPoll(Object.assign(new Error('bad request'), { status: 400 }), 0), false);
  assert.equal(shouldRetryPoll(Object.assign(new Error('forbidden'), { status: 403 }), 0), false);
});

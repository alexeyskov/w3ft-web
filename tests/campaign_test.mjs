import test from 'node:test';
import assert from 'node:assert/strict';
import {prepareCampaign, campaignBlob} from '../web/runtime/campaign.mjs';

// Two synthetic MPQ v0 archives. Only the encrypted hash and block tables
// are precomputed (four slots, two raw members). No game data is required.
function fixture({version=28, lua=false} = {}) {
  const info = Buffer.alloc(147);
  info.writeUInt32LE(version, 0);
  info.writeUInt32LE(1, 12);
  info.writeUInt32LE(31, 16);
  info.writeUInt32LE(Number(lua), 139);
  info.writeUInt32LE(1, 143);
  const chapter = new Blob([
    Buffer.from('4d50511a20000000690100000000030009010000490100000400000002000000', 'hex'),
    info, 'call CameraSetupSetField(gg_cam_Start, CAMERA_FIELD_NEARZ, 20.0, 0.0)\r\ncall KeepMe()\r\n',
    // war3map.w3i, war3map.j
    Buffer.from('MzDDeSjZMpi8c2+fsohO6ReiBITEQL/KY797mAznGX5l06SF8lx9Wf4SLGoSF4jps5Qhbd3eQbvBTo6b0Q3h4atnSD0y0wjK9bs1+E+FM+iVF6Wywxnr7SwTV5COHOWk', 'base64'),
  ]);
  const original = new Blob([
    Buffer.from('4d50511a200000001302000000000300b3010000f30100000400000002000000', 'hex'),
    Uint8Array.of(1), new Uint8Array(11), '|cffaaff00Example|r\0level.w3x\0', chapter,
    // war3campaign.w3f, level.w3x
    Buffer.from('MzDDeSjZMpi8c2+fsohO6ReiBITEQL/KY797mAznGX4Ylt9XNWwJ+iWkBMwZzXKGF0DruciSKtRWhCK+BPb7VqtnSD2L0wjK17o1+F13M+i+SqOy08ev7TtnsYh5y4mo', 'base64'),
  ]);
  return {original, chapter};
}

test('a map renamed .w3n, a ZIP and truncated campaign tables are rejected', async () => {
  const {original, chapter} = fixture();
  for (const file of [chapter, new Blob(['PK\x03\x04', Buffer.alloc(512)]), original.slice(0, -1)]) {
    assert.equal(await prepareCampaign(file, 'invalid'), null);
  }
});

test('a classic campaign retains its original bytes, a bare MPQ gains a listing header', async () => {
  const {original} = fixture({version:25});
  const prepared = await prepareCampaign(original, 'untitled');
  assert.equal(prepared.title, 'Example');
  assert.equal(prepared.adapted, false);
  const listed = campaignBlob(original, prepared.parts);
  assert.equal(await listed.slice(0, 4).text(), 'HM3W');
  assert.equal(await listed.slice(8, 16).text(), 'Example\0');
  assert.deepEqual(await listed.slice(512).arrayBuffer(), await original.arrayBuffer());
  const classic = await prepareCampaign(listed, 'other');
  assert.equal(classic.title, 'Example');
  assert.equal(campaignBlob(listed, classic.parts), listed);
});

test('1.31 JASS chapters gain classic metadata and script only in the mounted view', async () => {
  const {original, chapter} = fixture();
  const prepared = await prepareCampaign(original, 'untitled');
  assert.equal(prepared.adapted, true);
  const mounted = campaignBlob(original, structuredClone(prepared.parts));
  const data = Buffer.from(await mounted.arrayBuffer());
  assert.equal(data.readUInt32LE(512 + 8), mounted.size - 512);
  const offset = 512 + original.size;
  assert.equal(data.readUInt32LE(offset + 8), data.length - offset);
  assert.equal(data.readUInt32LE(offset + chapter.size), 25);
  assert.equal(data.subarray(offset + chapter.size + 127).toString(), '\r\ncall KeepMe()\r\n');
  assert.equal((await prepareCampaign(mounted, 'again')).parts, null);
  assert.equal(await original.slice(0, 4).text(), 'MPQ\x1a');
  assert.equal((await prepareCampaign(fixture({lua:true}).original, 'lua')).adapted, false);
});

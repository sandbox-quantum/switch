import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { z } from 'zod';
import {
  readToldRoomInstructions,
  recordToldRoomInstructions,
  roomInstructionsNote,
  roomInstructionsUnreadNote,
  roomSkillsNote,
  roomSkillsText,
} from './told-room-instructions';

const roots: string[] = [];
afterEach(async () => {
  for (const root of roots.splice(0)) await rm(root, { recursive: true, force: true });
});

describe('roomInstructionsNote', () => {
  it('tells a room’s instructions the first time, and nothing for a room without any', () => {
    const note = roomInstructionsNote('room-1', 'Sign every reply.', undefined);
    expect(note).toContain('Room room-1 has instructions of its own');
    expect(note).toContain('BEGIN ROOM INSTRUCTIONS\nSign every reply.\nEND ROOM INSTRUCTIONS');
    expect(roomInstructionsNote('room-1', '', undefined)).toBeNull();
  });

  it('says nothing again until they change, then tells the change or the removal', () => {
    expect(roomInstructionsNote('room-1', 'Sign every reply.', 'Sign every reply.')).toBeNull();
    expect(roomInstructionsNote('room-1', 'Be brief.', 'Sign every reply.')).toContain(
      "Room room-1's instructions were changed"
    );
    expect(roomInstructionsNote('room-1', '  ', 'Sign every reply.')).toContain(
      "Room room-1's instructions were removed"
    );
    expect(roomInstructionsNote('room-1', '', '')).toBeNull();
  });

  it('tells the agent how to read them itself when they could not be read', () => {
    expect(roomInstructionsUnreadNote('room-1', 'Switch is down')).toContain(
      'call connect_to_room with room_id room-1 and include_general_instructions false'
    );
  });
});

it('keeps what each room was told across a restart, and starts empty', async () => {
  const root = await mkdtemp(join(tmpdir(), 'told-room-'));
  roots.push(root);
  expect(await readToldRoomInstructions(root)).toEqual({ rooms: {}, skills: {} });
  const told = {
    rooms: { 'room-1': 'Sign every reply.', 'room-2': '' },
    skills: { 'room-1': '- dow: Say what day it is.' },
  };
  await recordToldRoomInstructions(root, told);
  expect(await readToldRoomInstructions(root)).toEqual(told);
  // The instructions record keeps the shape an older host reads strictly,
  // so rolling a host back doesn't crash it on the skills: those are kept
  // in a file of their own.
  expect(
    z
      .strictObject({ rooms: z.record(z.string(), z.string()) })
      .parse(JSON.parse(await readFile(join(root, 'room-instructions.json'), 'utf8')))
  ).toEqual({ rooms: told.rooms });
  // Without that file (a host from before skills were told), no skills.
  await rm(join(root, 'room-skills.json'));
  await writeFile(
    join(root, 'room-instructions.json'),
    JSON.stringify({ rooms: { 'room-1': 'x' } })
  );
  expect(await readToldRoomInstructions(root)).toEqual({ rooms: { 'room-1': 'x' }, skills: {} });
});

describe('roomSkillsNote', () => {
  it('lists the skills the agent gets, never one it has its own of, and tells it to read one', () => {
    const text = roomSkillsText([
      { name: 'thanks', description: 'A haiku\nof thanks.' },
      { name: 'dow', description: 'Say what day it is.' },
      { name: 'mine', description: 'Theirs.', yours_instead: true },
    ]);
    expect(text.text).toBe('- dow: Say what day it is.\n- thanks: A haiku of thanks.');
    expect(roomSkillsText([{ name: 'bare', description: '  ' }]).text).toBe('- bare');
    const note = roomSkillsNote('room-1', text, undefined)!;
    expect(note).toContain('Room room-1 has skills for you');
    expect(note).toContain('read_skill');
    expect(note).toContain(`BEGIN ROOM SKILLS\n${text.text}\nEND ROOM SKILLS`);
  });

  it('says nothing again until the list changes, then tells the change or that none are left', () => {
    const listed = (text: string) => ({ text, listed: text ? 1 : 0, installed: 0 });
    expect(roomSkillsNote('room-1', listed('- dow: x'), '- dow: x')).toBeNull();
    expect(roomSkillsNote('room-1', listed(''), undefined)).toBeNull();
    expect(roomSkillsNote('room-1', listed('- thanks: y'), '- dow: x')).toContain(
      "Room room-1's skills changed"
    );
    expect(roomSkillsNote('room-1', listed(''), '- dow: x')).toContain(
      'Room room-1 no longer has skills for you'
    );
  });
});

describe('a room skill the agent now has its own of', () => {
  it('is said to be its own, never to no longer apply, beside one that is gone or still listed', () => {
    const told = '- dow: Say what day it is.\n- thanks: A haiku of thanks.';
    const gone = roomSkillsNote(
      'room-1',
      roomSkillsText([{ name: 'dow', description: 'Say what day it is.', yours_instead: true }]),
      told
    )!;
    expect(gone).toBe(
      '[Switch] Room room-1 no longer has skills of its own for you: thanks no longer applies. dow is one of your own skills now: use it as your own.'
    );
    const listed = roomSkillsNote(
      'room-1',
      roomSkillsText([
        { name: 'dow', description: 'Say what day it is.', yours_instead: true },
        { name: 'thanks', description: 'A haiku of thanks.' },
      ]),
      told
    )!;
    expect(listed).toContain('dow is one of your own skills now');
    // One it was never told of for the room isn't brought up.
    expect(
      roomSkillsNote(
        'room-1',
        roomSkillsText([
          { name: 'mine', description: 'Theirs.', yours_instead: true },
          { name: 'thanks', description: 'A haiku of thanks.' },
        ]),
        '- dow: Say what day it is.'
      )
    ).not.toContain('mine');
    expect(listed).toContain('BEGIN ROOM SKILLS\n- thanks: A haiku of thanks.\nEND ROOM SKILLS');
  });
});

describe('room skills already on disk', () => {
  it('are marked installed, and the note says to use them as the agent’s own', () => {
    const all = roomSkillsText(
      [
        { name: 'dow', description: 'Say what day it is.' },
        { name: 'thanks', description: 'A haiku of thanks.' },
      ],
      new Set(['dow', 'thanks', 'runbook'])
    );
    expect(all.text).toBe(
      '- dow: Say what day it is. (installed)\n- thanks: A haiku of thanks. (installed)'
    );
    const note = roomSkillsNote('room-1', all, undefined)!;
    expect(note).toContain('installed with your own skills: use one when it fits');
    expect(note).not.toContain('read_skill');

    const some = roomSkillsText(
      [
        { name: 'dow', description: 'Say what day it is.' },
        { name: 'later', description: 'Not on disk yet.' },
      ],
      new Set(['dow'])
    );
    expect(some.text).toBe('- dow: Say what day it is. (installed)\n- later: Not on disk yet.');
    expect(roomSkillsNote('room-1', some, undefined)).toContain(
      'Those marked (installed) are among your own skills already; read any other with read_skill'
    );
  });

  it('are counted from the skills, not from a description that ends the same way', () => {
    const skills = roomSkillsText([
      { name: 'dow', description: 'Say what day it is.' },
      { name: 'lookalike', description: 'Ends like a mark (installed)' },
    ]);
    expect(skills.installed).toBe(0);
    expect(roomSkillsNote('room-1', skills, undefined)).toContain(
      'When one fits what you are asked there, read it with read_skill'
    );
    // Alone, it still isn't taken for one already installed.
    const alone = roomSkillsText([{ name: 'lookalike', description: 'Ends like (installed)' }]);
    expect(roomSkillsNote('room-1', alone, undefined)).toContain('read it with read_skill');
  });
});

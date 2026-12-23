import { describe, expect, it } from 'vitest';
import { StreamedToolInput } from './streamed-tool-input';

function read(fragments: string[]): Record<string, string> {
  const input = new StreamedToolInput();
  for (const fragment of fragments) input.push(fragment);
  return input.fields;
}

describe('StreamedToolInput', () => {
  it('keeps each top-level string once it is written whole', () => {
    const input = new StreamedToolInput();
    expect(input.push('{"file_path": "/tmp/a')).toBe(false);
    expect(input.fields).toEqual({});
    expect(input.push('.txt", "content": "half')).toBe(true);
    expect(input.fields).toEqual({ file_path: '/tmp/a.txt' });
    expect(input.push(' a line"}')).toBe(true);
    expect(input.fields).toEqual({ file_path: '/tmp/a.txt', content: 'half a line' });
  });

  it('reads the same whatever the fragments are cut into', () => {
    const json = JSON.stringify({
      command: 'echo "a \\ b" && printf \'é\\n\'',
      timeout: 5000,
      description: 'Say “hi” — twice\n',
      run_in_background: false,
    });
    const expected = {
      command: 'echo "a \\ b" && printf \'é\\n\'',
      description: 'Say “hi” — twice\n',
    };
    expect(read([json])).toEqual(expected);
    expect(read(json.split(''))).toEqual(expected);
    expect(read(['', json.slice(0, 17), '', json.slice(17)])).toEqual(expected);
  });

  it('decodes escapes cut across fragments', () => {
    expect(read(['{"path": "a\\', 'u00e9\\', '"b\\', '\\"}'])).toEqual({ path: 'aé"b\\' });
  });

  it('passes over nested values, keeping only the top level', () => {
    const json = JSON.stringify({
      edits: [{ old_string: 'a", "file_path": "/wrong', new_string: '}' }],
      options: { file_path: '/also/wrong', deep: ['x', { y: 'z' }] },
      file_path: '/tmp/a.txt',
    });
    expect(read(json.split(''))).toEqual({ file_path: '/tmp/a.txt' });
  });

  it('does not keep a long value, and reads on past it', () => {
    const json = JSON.stringify({ content: 'x'.repeat(50_000), file_path: '/tmp/a.txt' });
    expect(read([json.slice(0, 30_000), json.slice(30_000)])).toEqual({ file_path: '/tmp/a.txt' });
  });

  it('stops reading input that is not the JSON it expects', () => {
    const input = new StreamedToolInput();
    expect(input.push('{"file_path": "a\\qb", "command": "ls"}')).toBe(false);
    expect(input.fields).toEqual({});
  });
});

import { describe, expect, it } from 'vitest';
import { wordList } from './word-list';

describe('wordList', () => {
  it('says one name alone', () => {
    expect(wordList(['Slack'], 'or')).toBe('Slack');
  });

  it('joins two with the conjunction', () => {
    expect(wordList(['Slack', 'Telegram'], 'or')).toBe('Slack or Telegram');
    expect(wordList(['Slack', 'Discord'], 'and')).toBe('Slack and Discord');
  });

  it('separates the rest with commas, and none before the last', () => {
    expect(wordList(['Slack', 'Microsoft Teams', 'Discord', 'Telegram'], 'and')).toBe(
      'Slack, Microsoft Teams, Discord and Telegram'
    );
  });
});

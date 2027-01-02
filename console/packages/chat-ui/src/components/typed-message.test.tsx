import { render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { withChatHost } from '../testing';
import { TypedMessage } from './typed-message';

describe('TypedMessage', () => {
  it('preserves single line breaks while typing so handoff to ChatMarkdown does not jump', () => {
    const { container } = render(withChatHost(<TypedMessage text={'First line\nSecond line'} />));
    const wrapper = container.firstElementChild;
    expect(wrapper?.className).toContain('whitespace-pre-line');
    expect(wrapper?.className).not.toContain('whitespace-normal');
    expect(container.querySelector('p')?.textContent).toContain('First line\nSecond line');
  });
});

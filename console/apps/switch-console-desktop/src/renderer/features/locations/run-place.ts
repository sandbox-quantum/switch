/** Where an agent runs: on this computer, or on the person's cloud box. */
export type RunPlace = 'local' | 'cloud';

/**
 * Which place to start on wherever an AI provider is picked with the place
 * it runs: the one with a provider ready to start with. Cloud boxes come
 * with every provider installed, so where nothing is ready here the box is
 * the place to sign one in; and where both have one ready, this computer,
 * which is already signed in. Null while it is not known whether anything
 * is ready here.
 */
export function defaultRunPlace(readyHere: boolean | null): RunPlace | null {
  if (readyHere === null) return null;
  return readyHere ? 'local' : 'cloud';
}

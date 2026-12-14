import { makeAutoObservable, observableRef } from 'mobx';

class ModalStore {
  activeModalId: string | null = null;
  // oxlint-disable-next-line typescript/no-explicit-any
  activeModalArgs: Record<string, any> | null = null;
  closeGuardActive = false;
  /**
   * Counts each time a modal opens from closed. The renderer keys the modal's
   * content on it, so a modal shown right after another closes starts fresh
   * rather than inheriting the closing one's state (CHOO-4818). Replacing the
   * modal while one is open (a transition) keeps the count.
   */
  openCount = 0;
  previousFocus: HTMLElement | null = null;

  constructor() {
    makeAutoObservable(this, {
      activeModalArgs: observableRef,
      previousFocus: observableRef,
    });
  }

  // oxlint-disable-next-line typescript/no-explicit-any
  setModal(id: string, args: Record<string, any>) {
    this.previousFocus = document.activeElement as HTMLElement | null;
    if (this.activeModalId === null) this.openCount += 1;
    this.activeModalId = id;
    this.activeModalArgs = args;
  }

  closeModal(_outcome: 'completed' | 'dismissed' = 'dismissed') {
    this.closeGuardActive = false;
    this.activeModalId = null;
    this.activeModalArgs = null;
  }

  get isOpen(): boolean {
    return this.activeModalId !== null;
  }
}

export const modalStore = new ModalStore();

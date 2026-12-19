import { getRuntimeConfig } from "./runtimeConfig";

export class SignInRequiredError extends Error {
  constructor(message = "Microsoft 365 への再サインインが必要です。") {
    super(message);
    this.name = "SignInRequiredError";
  }
}

let signInRequired = false;
const listeners = new Set<() => void>();

function notify(): void {
  for (const listener of listeners) listener();
}

export function requestSignIn(): SignInRequiredError {
  if (!signInRequired) {
    signInRequired = true;
    notify();
  }
  return new SignInRequiredError();
}

export function clearSignInRequired(): void {
  if (!signInRequired) return;
  signInRequired = false;
  notify();
}

export function getSignInRequired(): boolean {
  return signInRequired;
}

export function subscribeSignInRequired(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function throwIfSignInRequired(response: Response): void {
  if (response.status === 401 && getRuntimeConfig().auth_enabled) {
    throw requestSignIn();
  }
}

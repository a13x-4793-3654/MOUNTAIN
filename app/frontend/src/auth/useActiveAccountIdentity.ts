import { useCallback, useSyncExternalStore } from "react";
import { useMsal } from "@azure/msal-react";

export function useActiveAccountIdentity(): string {
  const { instance } = useMsal();
  const subscribe = useCallback((notify: () => void) => {
    const id = instance.addEventCallback(notify);
    return () => { if (id) instance.removeEventCallback(id); };
  }, [instance]);
  const getIdentity = useCallback(() => {
    const account = instance.getActiveAccount() ?? instance.getAllAccounts()[0];
    return account ? JSON.stringify([account.homeAccountId, account.localAccountId, account.tenantId]) : "";
  }, [instance]);
  // An active-account change need not change MSAL's accounts array.
  return useSyncExternalStore(subscribe, getIdentity);
}

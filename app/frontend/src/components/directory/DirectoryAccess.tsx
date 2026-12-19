import { ReactNode, useEffect, useState } from "react";
import { flushSync } from "react-dom";
import { useMsal } from "@azure/msal-react";
import { Button, MessageBar, MessageBarBody, Spinner } from "@fluentui/react-components";
import { DirectoryAccess, directoryError, getDirectoryAccess } from "../../api/directory";
import { useAuth } from "../../auth/AuthContext";

export function DirectoryAccessGate({ children }: { children: (access: DirectoryAccess) => ReactNode }) {
  const { me } = useAuth();
  const { instance } = useMsal();
  const [access, setAccess] = useState<DirectoryAccess | null>(null);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const identity = `${me?.id}:${me?.is_admin}:${me?.roles?.join(",")}`;
  useEffect(() => {
    const identityOfAccount = () => {
      const account = instance.getActiveAccount() ?? instance.getAllAccounts()[0];
      return account ? `${account.tenantId}:${account.homeAccountId}:${account.localAccountId}` : "";
    };
    let accountIdentity = identityOfAccount();
    const callback = instance.addEventCallback(() => {
      const next = identityOfAccount();
      if (accountIdentity === next) return;
      accountIdentity = next;
      // An Entra identity switch is a document boundary: discard all private views, proofs and memory caches.
      flushSync(() => { setAccess(null); setError(""); });
      window.location.reload();
    });
    return () => { if (callback) instance.removeEventCallback(callback); };
  }, [instance]);
  useEffect(() => {
    const controller = new AbortController();
    setAccess(null); setError("");
    getDirectoryAccess(controller.signal)
      .then((result) => { if (!controller.signal.aborted) setAccess(result); })
      .catch((failure: unknown) => { if (!controller.signal.aborted) setError(directoryError(failure)); });
    return () => controller.abort();
  }, [identity, revision]);
  if (error) return <>
    <MessageBar intent="error" role="alert"><MessageBarBody>{error}</MessageBarBody></MessageBar>
    <Button onClick={() => setRevision((value) => value + 1)}>利用権限を再確認</Button>
  </>;
  if (!access) return <Spinner label="AD の利用権限を確認中…" />;
  return <>{children(access)}</>;
}

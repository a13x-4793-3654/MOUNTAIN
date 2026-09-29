import { useState } from "react";
import {
  Button, Dialog, DialogActions, DialogBody, DialogContent, DialogSurface, DialogTitle, Field, MessageBar,
  MessageBarBody, Textarea,
} from "@fluentui/react-components";
import { errorText, useJitStyles } from "./shared";

// 確認と任意／必須のコメント入力を伴う操作ダイアログ。
export default function ActionDialog({
  open, title, message, confirmLabel, comment = "none", onConfirm, onClose,
}: {
  open: boolean; title: string; message: string; confirmLabel: string;
  comment?: "none" | "optional" | "required";
  onConfirm: (comment: string) => Promise<void>; onClose: () => void;
}) {
  const s = useJitStyles();
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const close = () => { if (!busy) { setText(""); setError(null); onClose(); } };
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await onConfirm(text.trim());
      setText("");
      onClose();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <Dialog open={open} onOpenChange={(_, d) => { if (!d.open) close(); }}>
      <DialogSurface>
        <DialogBody>
          <DialogTitle>{title}</DialogTitle>
          <DialogContent className={s.form}>
            <span>{message}</span>
            {comment !== "none" && (
              <Field label={comment === "required" ? "コメント（必須）" : "コメント（任意）"} required={comment === "required"}>
                <Textarea value={text} maxLength={500} onChange={(_, d) => setText(d.value)} />
              </Field>
            )}
            {error && <MessageBar intent="error"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
          </DialogContent>
          <DialogActions>
            <Button onClick={close} disabled={busy}>キャンセル</Button>
            <Button appearance="primary" disabled={busy || (comment === "required" && !text.trim())}
              onClick={() => void submit()}>
              {busy ? "処理中…" : confirmLabel}
            </Button>
          </DialogActions>
        </DialogBody>
      </DialogSurface>
    </Dialog>
  );
}

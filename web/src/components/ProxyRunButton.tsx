export type PendingAction = 'start' | 'stop' | 'system' | null;

type Props = {
  running: boolean | null;
  pending: PendingAction;
  sessionExpired: boolean;
  onToggle: () => void;
};

export default function ProxyRunButton({ running, pending, sessionExpired, onToggle }: Props) {
  // The two old buttons both looked clickable. Offer only the action confirmed by the listener state.
  //
  // 之前两个按钮看起来都能点。现在只提供监听状态对应的操作，首次确认前也不允许误启动。
  const disabled = running === null || pending !== null || sessionExpired;
  let label = running === null ? '检测中' : running ? '停止' : '启动';
  if (pending === 'start') label = '启动中';
  if (pending === 'stop') label = '停止中';

  return (
    <button
      type="button"
      className={running ? 'proxy-run stop' : 'proxy-run'}
      disabled={disabled}
      onClick={onToggle}
    >
      {label}
    </button>
  );
}

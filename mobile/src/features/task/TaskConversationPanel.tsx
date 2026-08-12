import React, { useCallback, useEffect, useRef, useState } from 'react';
import { AppState, Pressable, ScrollView, Text, TextInput, View } from 'react-native';
import AsyncStorage from '@react-native-async-storage/async-storage';
import * as Clipboard from 'expo-clipboard';
import { ApiError } from '@/api/client';
import {
  cancelUserTask,
  listUserTaskEventsHistory,
  sendUserTaskMessage,
  streamTaskEvents,
  type TaskEvent,
  type UserTaskDetail,
  type UserTaskEventRow,
} from '@/api/task';
import { MAX_ATTACHMENTS, pickImages, uploadTaskImage, type UploadedAttachment } from '@/api/upload';
import { CopySheet, SkillSheet } from '@/components/sheets';
import { MicButton } from '@/components/MicButton';
import { useSpeechToText } from '@/speech/useSpeechToText';
import { EmptyView, Ring } from '@/components/ui';
import type { AvailableCommand } from '@/messages/handler';
import { Icons } from '@/components/Icons';
import { spacing, useTheme } from '@/theme';

const TASK_DRAFT_KEY = (taskId: string) => `monkeycode:task-draft:${taskId}`;
const QUICK_PROMPTS: { label: string; text: string }[] = [
  { label: '继续', text: '继续' },
  { label: '你决定', text: '你决定' },
  { label: '提交代码', text: '提交代码' },
];

interface DisplayEvent {
  id: string;
  kind: string;
  text: string;
  time: number;
  seq?: number;
}

type PendingAttachment = {
  key: string;
  filename: string;
  status: 'uploading' | 'done' | 'error';
  uploaded?: UploadedAttachment;
};

function eventText(event: TaskEvent): string {
  if (typeof event.text === 'string') return event.text;
  if (typeof event.content === 'string') return event.content;
  if (typeof event.message === 'string') return event.message;
  try { return JSON.stringify(event); } catch { return String(event); }
}

function rowText(row: UserTaskEventRow): string {
  const payload = row.payload;
  if (payload) {
    const keys: (keyof Record<string, unknown>)[] = ['text', 'content', 'message'];
    for (const key of keys) {
      if (typeof payload[key] === 'string') return payload[key] as string;
    }
    try { return JSON.stringify(payload); } catch { /* fall through */ }
  }
  return row.event_type || row.kind;
}

export function TaskConversationPanel({ task, onResult }: { task: UserTaskDetail; onResult: () => void }) {
  const t = useTheme();
  const [events, setEvents] = useState<DisplayEvent[]>([]);
  const [message, setMessage] = useState('');
  const [sending, setSending] = useState(false);
  const [error, setError] = useState('');
  const [historyDone, setHistoryDone] = useState(false);
  const [nextBefore, setNextBefore] = useState<number | null>(null);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [copyTarget, setCopyTarget] = useState<string | null>(null);
  const [attachments, setAttachments] = useState<PendingAttachment[]>([]);
  const [skillPickerOpen, setSkillPickerOpen] = useState(false);
  const [availableSkills, setAvailableSkills] = useState<AvailableCommand[]>([]);
  const [contextUsage, setContextUsage] = useState<{ used: number; size: number } | null>(null);
  const seenSeqs = useRef<Set<number>>(new Set());
  const streamRef = useRef<{ cancel: () => void } | null>(null);
  const scrollRef = useRef<ScrollView>(null);

  // Restore the per-task draft (survives app restart). Saved on message change
  // with a small debounce so typing doesn't thrash AsyncStorage.
  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const saved = await AsyncStorage.getItem(TASK_DRAFT_KEY(task.id));
        if (active && saved) setMessage(saved);
      } catch { /* draft is best-effort */ }
    })();
    return () => { active = false; };
  }, [task.id]);

  const draftTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const onMessageChange = useCallback((text: string) => {
    setMessage(text);
    if (draftTimer.current) clearTimeout(draftTimer.current);
    draftTimer.current = setTimeout(() => {
      AsyncStorage.setItem(TASK_DRAFT_KEY(task.id), text).catch(() => undefined);
    }, 400);
  }, [task.id]);

  const onSpeechText = useCallback((text: string) => {
    setMessage((current) => (current ? `${current} ${text}` : text));
  }, []);
  const onSpeechError = useCallback((msg: string) => { setError(msg); }, []);
  const speech = useSpeechToText({ onText: onSpeechText, onError: onSpeechError });

  useEffect(() => {
    const commands = (task.skill_config || []).flatMap((item) => {
      const name = String(item.name || item.command || '').replace(/^\//, '').trim();
      if (!name) return [];
      return [{ name, description: typeof item.description === 'string' ? item.description : undefined }];
    });
    setAvailableSkills(commands);
  }, [task.skill_config]);

  const copyAll = useCallback(async (text: string) => {
    try { await Clipboard.setStringAsync(text); setCopyTarget(null); } catch { /* ignore */ }
  }, []);

  const appendEvent = useCallback((event: TaskEvent) => {
    const raw = event as Record<string, unknown>;
    const usage = (raw.context_usage || raw.contextUsage || raw.usage) as Record<string, unknown> | undefined;
    const used = Number(usage?.used ?? usage?.input_tokens ?? NaN);
    const size = Number(usage?.size ?? usage?.context_size ?? NaN);
    if (Number.isFinite(used) && Number.isFinite(size) && size > 0) {
      setContextUsage({ used: Math.max(0, used), size });
    }
    setEvents((current) => [...current, { id: `${Date.now()}-${current.length}`, kind: event.kind, text: eventText(event), time: Date.now() }]);
    if (event.kind === 'result') onResult();
  }, [onResult]);

  const displayHistoryRows = useCallback((rows: UserTaskEventRow[]) => rows
    .filter((row) => !seenSeqs.current.has(row.seq))
    .map((row) => {
      seenSeqs.current.add(row.seq);
      return { id: `h-${row.seq}`, kind: row.kind, text: rowText(row), time: 0, seq: row.seq };
    }), []);

  // Load the latest persisted events once on mount. Older rows are pulled via
  // the exclusive ``next_before`` cursor so reconnect/history pagination does
  // not duplicate messages.
  useEffect(() => {
    let active = true;
    setHistoryDone(false);
    setNextBefore(null);
    seenSeqs.current = new Set();
    (async () => {
      try {
        const page = await listUserTaskEventsHistory(task.id, undefined, 50);
        if (!active) return;
        setEvents(displayHistoryRows(page.rows || []));
        setNextBefore(page.next_before ?? null);
      } catch {
        // History is best-effort; live stream still works without it.
        if (active) setEvents([]);
      } finally {
        if (active) setHistoryDone(true);
      }
    })();
    return () => { active = false; };
  }, [displayHistoryRows, task.id]);

  const loadOlder = useCallback(async () => {
    if (!nextBefore || loadingOlder) return;
    setLoadingOlder(true);
    try {
      const page = await listUserTaskEventsHistory(task.id, nextBefore, 50);
      const older = displayHistoryRows(page.rows || []);
      setEvents((current) => [...older, ...current]);
      setNextBefore(page.next_before ?? null);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '加载历史失败');
    } finally {
      setLoadingOlder(false);
    }
  }, [displayHistoryRows, loadingOlder, nextBefore, task.id]);

  // Connect one SSE while the runtime is live. Pause on background, reconnect
  // on foreground (the route's refresh re-reads detail/stats/logs separately).
  useEffect(() => {
    if (!task.node_session_id) return;
    if (task.status !== 'pending' && task.status !== 'processing') return;
    let active = true;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

    const open = () => {
      const handle = streamTaskEvents(task.id, (event) => { if (active) appendEvent(event); });
      streamRef.current = handle;
      handle.done.catch((error) => {
        if (active && !(error instanceof ApiError && error.status === 409)) {
          setError(error instanceof Error ? error.message : '任务事件连接失败');
        }
      });
    };
    open();

    const onAppState = (state: string) => {
      if (state === 'active') {
        streamRef.current?.cancel();
        reconnectTimer = setTimeout(() => { if (active) open(); }, 200);
      } else {
        streamRef.current?.cancel();
        streamRef.current = null;
      }
    };
    const sub = AppState.addEventListener('change', onAppState);

    return () => {
      active = false;
      if (reconnectTimer) clearTimeout(reconnectTimer);
      streamRef.current?.cancel();
      streamRef.current = null;
      sub.remove();
    };
  }, [appendEvent, task.id, task.node_session_id, task.status]);

  useEffect(() => { scrollRef.current?.scrollToEnd({ animated: true }); }, [events]);

  const submit = async () => {
    const text = message.trim();
    const readyAttachments = attachments.flatMap((item) => item.status === 'done' && item.uploaded ? [item.uploaded] : []);
    if (!text && !readyAttachments.length) return;
    if (attachments.some((item) => item.status === 'uploading')) {
      setError('附件仍在上传，请稍候');
      return;
    }
    setSending(true);
    try {
      await sendUserTaskMessage(task.id, text, readyAttachments);
      setMessage('');
      setAttachments([]);
      AsyncStorage.removeItem(TASK_DRAFT_KEY(task.id)).catch(() => undefined);
      const displayText = [text, ...readyAttachments.map((a) => `📎 ${a.filename}`)].filter(Boolean).join('\n');
      setEvents((current) => [...current, { id: `${Date.now()}-user`, kind: 'user', text: displayText, time: Date.now() }]);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : (e as Error)?.message || '发送失败');
    } finally {
      setSending(false);
    }
  };

  const addAttachments = useCallback(async () => {
    const remaining = MAX_ATTACHMENTS - attachments.length;
    if (remaining <= 0) { setError(`最多添加 ${MAX_ATTACHMENTS} 张图片`); return; }
    try {
      const picked = await pickImages(remaining);
      for (const image of picked) {
        const key = `${Date.now()}-${image.name}-${Math.random()}`;
        setAttachments((current) => [...current, { key, filename: image.name, status: 'uploading' }]);
        void uploadTaskImage(task.id, image).then((uploaded) => {
          setAttachments((current) => current.map((item) => item.key === key ? { ...item, filename: uploaded.filename, status: 'done', uploaded } : item));
        }).catch((e) => {
          setAttachments((current) => current.map((item) => item.key === key ? { ...item, status: 'error' } : item));
          setError(e instanceof Error ? e.message : '附件上传失败');
        });
      }
    } catch (e) { setError(e instanceof Error ? e.message : '选择图片失败'); }
  }, [attachments.length, task.id]);

  const sendQuick = useCallback((text: string) => {
    if (sending) return;
    void (async () => {
      setSending(true);
      try {
        await sendUserTaskMessage(task.id, text);
        setEvents((current) => [...current, { id: `${Date.now()}-q`, kind: 'user', text, time: Date.now() }]);
      } catch (e) {
        setError(e instanceof ApiError ? e.message : '发送失败');
      } finally {
        setSending(false);
      }
    })();
  }, [sending, task.id]);

  const pickSkill = useCallback((name: string) => {
    setSkillPickerOpen(false);
    onMessageChange(`/${name} `);
  }, [onMessageChange]);

  const contextPercent = contextUsage ? Math.min(1, Math.max(0, contextUsage.used / contextUsage.size)) : 0;

  const cancel = async () => {
    try { await cancelUserTask(task.id); } catch (e) { setError(e instanceof ApiError ? e.message : (e as Error)?.message || '取消失败'); }
  };

  if (!task.node_session_id) {
    return <View style={{ flex: 1, paddingTop: 50 }}><EmptyView icon="alert" title="任务当前没有可用运行时" subtitle="重启任务后可恢复实时对话。" /></View>;
  }

  return (
    <View style={{ flex: 1 }}>
      <ScrollView ref={scrollRef} contentContainerStyle={{ paddingHorizontal: spacing.pad, paddingTop: 12, paddingBottom: 16, gap: 9 }}>
        {nextBefore ? (
          <Pressable onPress={() => void loadOlder()} disabled={loadingOlder} style={{ alignSelf: 'center', paddingHorizontal: 14, paddingVertical: 7, borderRadius: 12, backgroundColor: t.bg3, opacity: loadingOlder ? 0.6 : 1 }}>
            <Text style={{ color: t.acTx, fontSize: 12, fontWeight: '700' }}>{loadingOlder ? '加载中…' : '加载更早记录'}</Text>
          </Pressable>
        ) : null}
        <View style={{ backgroundColor: t.bg2, borderRadius: 14, padding: 13 }}>
          <Text style={{ color: t.tx3, fontSize: 11.5, fontWeight: '700', marginBottom: 6 }}>初始任务</Text>
          <Text selectable style={{ color: t.tx, fontSize: 13.5, lineHeight: 20 }}>{task.content}</Text>
        </View>
        {contextUsage ? (
          <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8, paddingHorizontal: 4 }}>
            <Ring value={contextPercent} size={24} sw={2.6} color={contextPercent > 0.85 ? t.red : contextPercent > 0.7 ? t.amber : t.acTx} />
            <Text style={{ color: t.tx3, fontSize: 11 }}>上下文 {Math.round(contextPercent * 100)}% · {contextUsage.used.toLocaleString()} / {contextUsage.size.toLocaleString()}</Text>
          </View>
        ) : null}
        {events.map((event) => (
          <Pressable key={event.id} onLongPress={() => setCopyTarget(event.text)} style={{ backgroundColor: event.kind === 'user' ? t.acGhost : t.bg2, borderRadius: 13, padding: 11, borderWidth: 1, borderColor: event.kind === 'result' ? t.add : t.line }}>
            <Text style={{ color: t.tx3, fontSize: 11, fontWeight: '700', marginBottom: 4 }}>{event.kind}</Text>
            <Text selectable style={{ color: t.tx, fontSize: 13, lineHeight: 19 }}>{event.text}</Text>
          </Pressable>
        ))}
        {events.length === 0 && historyDone ? <Text style={{ color: t.tx3, fontSize: 12, textAlign: 'center', paddingTop: 16 }}>本次连接的实时输出将显示在这里</Text> : null}
        {error ? <Text style={{ color: t.red, fontSize: 12 }}>{error}</Text> : null}
      </ScrollView>
      <ScrollView horizontal showsHorizontalScrollIndicator={false} contentContainerStyle={{ paddingHorizontal: spacing.pad, paddingBottom: 6, gap: 7 }}>
        {availableSkills.length ? (
          <Pressable onPress={() => setSkillPickerOpen(true)} disabled={sending || task.status !== 'processing'} style={{ paddingHorizontal: 12, height: 30, borderRadius: 15, backgroundColor: t.acGhost, alignItems: 'center', justifyContent: 'center', opacity: sending || task.status !== 'processing' ? 0.5 : 1 }}>
            <Text style={{ color: t.acTx, fontSize: 12.5, fontWeight: '700' }}>使用技能</Text>
          </Pressable>
        ) : null}
        {QUICK_PROMPTS.map((p) => (
          <Pressable key={p.label} onPress={() => sendQuick(p.text)} disabled={sending || task.status !== 'processing'} style={({ pressed }) => [{ paddingHorizontal: 12, height: 30, borderRadius: 15, backgroundColor: t.acGhost, alignItems: 'center', justifyContent: 'center', opacity: sending || task.status !== 'processing' ? 0.5 : 1 }, pressed && { opacity: 0.7 }]}>
            <Text style={{ color: t.acTx, fontSize: 12.5, fontWeight: '700' }}>{p.label}</Text>
          </Pressable>
        ))}
      </ScrollView>
      {attachments.length ? <ScrollView horizontal showsHorizontalScrollIndicator={false} contentContainerStyle={{ paddingHorizontal: spacing.pad, paddingBottom: 5, gap: 7 }}>{attachments.map((item) => (
        <View key={item.key} style={{ minHeight: 30, maxWidth: 180, flexDirection: 'row', alignItems: 'center', gap: 6, paddingHorizontal: 9, borderRadius: 10, backgroundColor: item.status === 'error' ? t.redGhost : t.bg3 }}>
          <Text numberOfLines={1} style={{ flexShrink: 1, color: item.status === 'error' ? t.red : t.tx2, fontSize: 11.5 }}>{item.status === 'uploading' ? '上传中 · ' : item.status === 'error' ? '失败 · ' : '已就绪 · '}{item.filename}</Text>
          <Pressable onPress={() => setAttachments((current) => current.filter((candidate) => candidate.key !== item.key))}><Icons.x size={13} color={t.tx3} sw={2} /></Pressable>
        </View>
      ))}</ScrollView> : null}
      <View style={{ flexDirection: 'row', alignItems: 'flex-end', gap: 8, paddingHorizontal: spacing.pad, paddingBottom: 10, paddingTop: 6 }}>
        <Pressable onPress={() => void addAttachments()} disabled={sending || task.status !== 'processing' || attachments.length >= MAX_ATTACHMENTS} style={{ width: 40, minHeight: 44, borderRadius: 13, backgroundColor: t.bg3, alignItems: 'center', justifyContent: 'center', opacity: attachments.length >= MAX_ATTACHMENTS ? 0.4 : 1 }}><Icons.plus size={18} color={t.acTx} sw={2.2} /></Pressable>
        <TextInput value={message} onChangeText={onMessageChange} editable={task.status === 'processing' && !sending} placeholder="继续向任务发送消息…" placeholderTextColor={t.tx3} multiline style={{ flex: 1, minHeight: 44, maxHeight: 120, borderRadius: 13, paddingHorizontal: 12, paddingVertical: 10, backgroundColor: t.bg3, color: t.tx, fontSize: 14 }} />
        {speech.available ? <MicButton status={speech.status} active={speech.active} onPress={speech.toggle} disabled={sending || task.status !== 'processing'} /> : null}
        <Pressable disabled={sending || task.status !== 'processing'} onPress={() => void submit()} style={{ width: 48, minHeight: 44, borderRadius: 13, backgroundColor: t.ac, alignItems: 'center', justifyContent: 'center', opacity: sending || task.status !== 'processing' ? 0.4 : 1 }}><Icons.arrowRight size={18} color={t.acInk} sw={2.3} /></Pressable>
        {task.status === 'processing' ? <Pressable onPress={() => void cancel()} style={{ width: 48, minHeight: 44, borderRadius: 13, backgroundColor: t.amber, alignItems: 'center', justifyContent: 'center' }}><Icons.stop size={18} color="#fff" sw={2.2} /></Pressable> : null}
      </View>
      <CopySheet visible={copyTarget !== null} text={copyTarget || ''} onClose={() => setCopyTarget(null)} onCopyAll={copyAll} />
      <SkillSheet visible={skillPickerOpen} commands={availableSkills} onPick={pickSkill} onClose={() => setSkillPickerOpen(false)} />
    </View>
  );
}

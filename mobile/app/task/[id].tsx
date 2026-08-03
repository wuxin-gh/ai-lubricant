/**
 * 任务详情（精简版）。
 *
 * 后端未实现 /tasks/rounds（对话历史）、/tasks/{id}/stream（实时流）、/tasks/control
 * （控制通道）、/files/download，且这些都依赖外部的 agent-compose 运行时。因此移动端
 * 任务详情暂时只展示任务元信息（标题/内容/状态/模型/统计）+ 终止/删除操作，对话与文件
 * 面板移除，待后端补齐后再接。
 */
import { useLocalSearchParams, useRouter } from 'expo-router';
import React, { useCallback, useEffect, useState } from 'react';
import { Alert, Pressable, ScrollView, StyleSheet, Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import * as Clipboard from 'expo-clipboard';
import { ApiError, deleteTask, getTaskDetail, stopTask } from '@/api/client';
import type { ProjectTask } from '@/api/types';
import { GlassNav, LoadingView, EmptyView, Toast } from '@/components/ui';
import { Icons } from '@/components/Icons';
import { ModelIcon } from '@/components/ModelIcon';
import { spacing, useTheme, type Theme } from '@/theme';
import { formatDateTime, formatTokens, modelDisplayName, taskDisplayName } from '@/utils/format';

const POLL_INTERVAL = 5000;

const STATUS_LABEL: Record<string, string> = {
  pending: '等待中',
  processing: '进行中',
  error: '出错',
  finished: '已完成',
};

function Stat({ label, value, t }: { label: string; value: React.ReactNode; t: Theme }) {
  return (
    <View style={{ flex: 1, borderRadius: 14, backgroundColor: t.bg2, paddingHorizontal: 14, paddingVertical: 11, ...t.shCard as any }}>
      <Text style={{ fontSize: 11.5, color: t.tx3, fontWeight: '600' }}>{label}</Text>
      <Text style={{ fontSize: 16, color: t.tx, fontWeight: '700', marginTop: 3 }}>{value}</Text>
    </View>
  );
}

export default function TaskDetailScreen() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const router = useRouter();
  const { id } = useLocalSearchParams<{ id: string }>();

  const [task, setTask] = useState<ProjectTask | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState<null | 'stop' | 'delete'>(null);
  const [toast, setToast] = useState<string | null>(null);

  const flashToast = useCallback((msg: string) => {
    setToast(msg);
    setTimeout(() => setToast(null), 1900);
  }, []);

  const load = useCallback(async () => {
    if (!id) return;
    try {
      const detail = await getTaskDetail(id);
      setTask(detail);
      setError('');
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '加载失败');
    } finally {
      setLoading(false);
    }
  }, [id]);

  useEffect(() => { load(); }, [load]);

  // 进行中/等待中时轮询状态，终态停止轮询。
  useEffect(() => {
    if (!id || !task) return;
    if (task.status !== 'pending' && task.status !== 'processing') return;
    const timer = setInterval(async () => {
      try { const d = await getTaskDetail(id); if (d) setTask(d); } catch { /* ignore */ }
    }, POLL_INTERVAL);
    return () => clearInterval(timer);
  }, [id, task?.status]);

  const onCopyId = useCallback(() => {
    if (!id) return;
    void Clipboard.setStringAsync(id);
    flashToast('任务 ID 已复制');
  }, [id, flashToast]);

  const onStop = useCallback(() => {
    if (!task || busy) return;
    Alert.alert('终止任务', `确定终止「${taskDisplayName(task)}」？`, [
      { text: '取消', style: 'cancel' },
      { text: '终止', style: 'destructive', onPress: async () => {
        setBusy('stop');
        try { await stopTask(task.id); flashToast('已终止'); await load(); }
        catch (e) { Alert.alert('终止失败', e instanceof ApiError ? e.message : '请稍后重试'); }
        finally { setBusy(null); }
      } },
    ]);
  }, [task, busy, load, flashToast]);

  const onDelete = useCallback(() => {
    if (!task || busy) return;
    Alert.alert('删除任务', `删除「${taskDisplayName(task)}」？此操作不可恢复。`, [
      { text: '取消', style: 'cancel' },
      { text: '删除', style: 'destructive', onPress: async () => {
        setBusy('delete');
        try { await deleteTask(task.id); router.back(); }
        catch (e) { Alert.alert('删除失败', e instanceof ApiError ? e.message : '请稍后重试'); }
        finally { setBusy(null); }
      } },
    ]);
  }, [task, busy, router]);

  if (loading) {
    return (
      <View style={{ flex: 1, backgroundColor: t.bg }}>
        <LoadingView label="加载任务详情…" />
        <GlassNav title="任务详情" onBack={() => router.back()} />
      </View>
    );
  }
  if (error && !task) {
    return (
      <View style={{ flex: 1, backgroundColor: t.bg }}>
        <EmptyView title="加载失败" subtitle={error} icon="alert" />
        <GlassNav title="任务详情" onBack={() => router.back()} />
      </View>
    );
  }

  const status = task?.status || 'pending';
  const statusColor = status === 'error' ? t.red : status === 'finished' ? t.acTx : status === 'processing' ? t.acTx : t.tx2;
  const tokens = task?.stats?.total_tokens;
  const interactive = status === 'processing' || status === 'pending';

  return (
    <View style={{ flex: 1, backgroundColor: t.bg }}>
      <ScrollView contentContainerStyle={{ paddingTop: insets.top + 64, paddingHorizontal: spacing.pad, paddingBottom: insets.bottom + 100 }}>
        <Pressable onLongPress={onCopyId} delayLongPress={450} style={{ alignSelf: 'flex-start' }}>
          <Text style={{ fontSize: 21, fontWeight: '800', letterSpacing: -0.3, color: t.tx }}>{taskDisplayName(task, '任务详情')}</Text>
        </Pressable>
        <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8, marginTop: 8 }}>
          <View style={{ paddingHorizontal: 10, paddingVertical: 3, borderRadius: 99, backgroundColor: t.bg3 }}>
            <Text style={{ fontSize: 12, fontWeight: '700', color: statusColor }}>{STATUS_LABEL[status] ?? status}</Text>
          </View>
          {task?.model ? (
            <View style={{ flexDirection: 'row', alignItems: 'center', gap: 6 }}>
              <ModelIcon model={task.model.model} size={14} />
              <Text numberOfLines={1} style={{ color: t.tx2, fontSize: 12.5, fontWeight: '500' }}>{modelDisplayName(task.model)}</Text>
            </View>
          ) : null}
          <Text style={{ marginLeft: 'auto', color: t.tx3, fontSize: 11.5 }}>{formatDateTime(task?.created_at)}</Text>
        </View>

        {task?.content ? (
          <View style={{ marginTop: 16, backgroundColor: t.bg2, borderRadius: 14, padding: 14, ...t.shCard as any }}>
            <Text style={{ fontSize: 12, fontWeight: '700', color: t.tx3, letterSpacing: 0.4, marginBottom: 8 }}>任务描述</Text>
            <Text style={{ fontSize: 14, color: t.tx, lineHeight: 21 }}>{task.content}</Text>
          </View>
        ) : null}

        {task?.summary ? (
          <View style={{ marginTop: 12, backgroundColor: t.bg2, borderRadius: 14, padding: 14, ...t.shCard as any }}>
            <Text style={{ fontSize: 12, fontWeight: '700', color: t.tx3, letterSpacing: 0.4, marginBottom: 8 }}>总结</Text>
            <Text style={{ fontSize: 14, color: t.tx, lineHeight: 21 }}>{task.summary}</Text>
          </View>
        ) : null}

        <View style={{ flexDirection: 'row', gap: 10, marginTop: 14 }}>
          <Stat label="状态" value={STATUS_LABEL[status] ?? status} t={t} />
          <Stat label="Token" value={tokens ? formatTokens(tokens) : '—'} t={t} />
        </View>

        <Text style={{ marginTop: 16, color: t.tx3, fontSize: 11.5, lineHeight: 17 }}>
          对话历史与文件查看依赖 agent-compose 运行时，移动端暂未开放，请在 Web 端查看完整对话。
        </Text>
      </ScrollView>

      <GlassNav title="任务详情" onBack={() => router.back()} />
      <View style={{ position: 'absolute', left: 0, right: 0, bottom: 0, paddingHorizontal: spacing.pad, paddingTop: 12, paddingBottom: insets.bottom + 12, backgroundColor: t.bg, borderTopWidth: StyleSheet.hairlineWidth, borderColor: t.line, flexDirection: 'row', gap: 10 }}>
        {interactive ? (
          <Pressable onPress={busy ? undefined : onStop} disabled={!!busy} style={({ pressed }) => [{ flex: 1, height: 54, borderRadius: 18, flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 7, backgroundColor: t.red }, t.shCard as any, busy && { opacity: 0.4 }, pressed && !busy && { transform: [{ scale: 0.97 }] }]}>
            <Icons.stop size={18} color="#fff" sw={2.2} />
            <Text style={{ color: '#fff', fontSize: 16, fontWeight: '700' }}>{busy === 'stop' ? '终止中…' : '终止任务'}</Text>
          </Pressable>
        ) : null}
        <Pressable onPress={busy ? undefined : onDelete} disabled={!!busy} style={({ pressed }) => [{ flex: 1, height: 54, borderRadius: 18, flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 7, backgroundColor: t.bg3 }, t.shCard as any, busy && { opacity: 0.4 }, pressed && !busy && { transform: [{ scale: 0.97 }] }]}>
          <Icons.trash size={18} color={t.tx} sw={2.2} />
          <Text style={{ color: t.tx, fontSize: 16, fontWeight: '700' }}>{busy === 'delete' ? '删除中…' : '删除任务'}</Text>
        </Pressable>
      </View>

      {toast ? <Toast text={toast} bottom={insets.bottom + 96} /> : null}
    </View>
  );
}

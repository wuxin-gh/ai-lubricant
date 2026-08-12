/**
 * 项目需求/Bug 列表 —— 对齐 Web 端 issues-tab。
 * 支持按类型（需求/Bug）筛选，点击行进入 /project/issue 详情，右下角新建。
 */
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import React, { useCallback, useMemo, useState } from 'react';
import { Pressable, RefreshControl, ScrollView, StyleSheet, Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { ApiError, listIssues } from '@/api/client';
import type { IssueType, ProjectIssue } from '@/api/types';
import { Icons } from '@/components/Icons';
import { Card, Chip, EmptyView, GlassNav, LoadingView, PrimaryButton } from '@/components/ui';
import { issueIsDone, issueNeedsConfirmation, issuePriorityLabel, issueStatusLabel, issueTypeLabel } from '@/utils/issues';
import { spacing, useTheme, type Theme } from '@/theme';

type Filter = 'all' | IssueType;
const FILTERS: { key: Filter; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'requirement', label: '需求' },
  { key: 'bug', label: 'Bug' },
];

function IssueRow({ issue, onPress, divider, t }: { issue: ProjectIssue; onPress: () => void; divider: boolean; t: Theme }) {
  const isBug = issue.type === 'bug';
  const done = issueIsDone(issue);
  const pending = issueNeedsConfirmation(issue);
  // 待确认高亮成琥珀色，是列表里唯一需要人工介入的状态。
  const statusColor = pending ? t.amber : done ? t.tx3 : t.acTx;
  const statusBg = pending ? t.amberGhost : done ? t.bg4 : t.acGhost;
  return (
    <Pressable
      onPress={onPress}
      style={({ pressed }) => [
        { flexDirection: 'row', alignItems: 'center', gap: 11, paddingVertical: 13, borderTopWidth: divider ? StyleSheet.hairlineWidth : 0, borderColor: t.line },
        pressed && { opacity: 0.55 },
      ]}
    >
      <View style={{ width: 32, height: 32, borderRadius: 9, backgroundColor: isBug ? t.redGhost : t.acGhost, alignItems: 'center', justifyContent: 'center' }}>
        <Icons.alert size={17} color={isBug ? t.red : t.acTx} sw={1.9} />
      </View>
      <View style={{ flex: 1, minWidth: 0 }}>
        <Text numberOfLines={1} style={{ fontSize: 14.5, fontWeight: '600', color: done ? t.tx2 : t.tx }}>
          {issue.title || '未命名'}
        </Text>
        <View style={{ flexDirection: 'row', alignItems: 'center', gap: 6, marginTop: 5 }}>
          <Chip color={isBug ? t.red : t.acTx} bg={isBug ? t.redGhost : t.acGhost}>{issueTypeLabel(issue.type)}</Chip>
          <Chip color={statusColor} bg={statusBg}>{issueStatusLabel(issue.status)}</Chip>
          <Text style={{ fontSize: 11.5, color: t.tx3 }}>P{issue.priority ?? 2} · {issuePriorityLabel(issue.priority)}</Text>
        </View>
      </View>
      <Icons.chevron size={16} color={t.tx3} sw={1.9} />
    </Pressable>
  );
}

export default function ProjectIssuesScreen() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const router = useRouter();
  const { id, name } = useLocalSearchParams<{ id: string; name?: string }>();
  const [issues, setIssues] = useState<ProjectIssue[]>([]);
  const [filter, setFilter] = useState<Filter>('all');
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    if (!id) return;
    try {
      setIssues(await listIssues(id));
      setError('');
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '加载失败，请重试');
    }
  }, [id]);

  useFocusEffect(
    useCallback(() => {
      let active = true;
      void load().finally(() => { if (active) setLoading(false); });
      return () => { active = false; };
    }, [load]),
  );

  const onRefresh = useCallback(async () => {
    setRefreshing(true);
    await load();
    setRefreshing(false);
  }, [load]);

  // 客户端筛选：列表规模小，避免每次切 tab 都往后端打一次请求。
  const shown = useMemo(
    () => (filter === 'all' ? issues : issues.filter((i) => i.type === filter)),
    [filter, issues],
  );

  return (
    <View style={{ flex: 1, backgroundColor: t.bg }}>
      {loading ? (
        <LoadingView label="加载需求中…" />
      ) : (
        <ScrollView
          contentContainerStyle={{ flexGrow: 1, paddingTop: insets.top + 108, paddingHorizontal: spacing.pad, paddingBottom: insets.bottom + 96 }}
          refreshControl={<RefreshControl refreshing={refreshing} onRefresh={onRefresh} tintColor={t.tx3} progressViewOffset={insets.top + 100} />}
        >
          {issues.length === 0 && error ? (
            <EmptyView icon="alert" title="加载失败" subtitle={`${error}\n下拉可重试`} />
          ) : shown.length === 0 ? (
            <EmptyView
              title={issues.length === 0 ? '还没有需求或 Bug' : `没有${filter === 'bug' ? ' Bug' : '需求'}`}
              subtitle={issues.length === 0 ? '点下方按钮创建第一条' : '换个筛选看看'}
            />
          ) : (
            <>
              {error ? <Text style={{ textAlign: 'center', color: t.tx3, fontSize: 12, marginBottom: 10 }}>刷新失败：{error}</Text> : null}
              <Card style={{ paddingHorizontal: 15, paddingVertical: 3 }}>
                {shown.map((issue, i) => (
                  <IssueRow
                    key={issue.id}
                    issue={issue}
                    divider={i !== 0}
                    t={t}
                    onPress={() => router.push({ pathname: '/project/issue', params: { projectId: id!, issueId: issue.id! } })}
                  />
                ))}
              </Card>
            </>
          )}
        </ScrollView>
      )}

      <GlassNav title={name || '需求与 Bug'} onBack={() => router.back()}>
        <View style={{ flexDirection: 'row', gap: 8, paddingHorizontal: spacing.pad, paddingBottom: 12 }}>
          {FILTERS.map((f) => {
            const on = f.key === filter;
            return (
              <Pressable
                key={f.key}
                onPress={() => setFilter(f.key)}
                style={{ paddingHorizontal: 14, paddingVertical: 7, borderRadius: 99, backgroundColor: on ? t.ac : t.bg3 }}
              >
                <Text style={{ fontSize: 12.5, fontWeight: '600', color: on ? t.acInk : t.tx2 }}>{f.label}</Text>
              </Pressable>
            );
          })}
        </View>
      </GlassNav>

      <View style={{ position: 'absolute', left: 0, right: 0, bottom: 0, paddingHorizontal: spacing.pad, paddingTop: 12, paddingBottom: insets.bottom + 12, backgroundColor: t.bg }}>
        <PrimaryButton block label="新建需求 / Bug" icon="plus" onPress={() => router.push({ pathname: '/project/new-issue', params: { projectId: id! } })} />
      </View>
    </View>
  );
}

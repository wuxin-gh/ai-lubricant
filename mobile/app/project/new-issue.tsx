/**
 * 新建需求 / Bug —— 对齐 Web create-issue 弹窗。
 * 类型（需求 / Bug）+ 优先级为分段选择，标题与描述为文本输入；
 * 提交后回到列表页（列表在 useFocusEffect 里自行重新拉取）。
 */
import { useLocalSearchParams, useRouter } from 'expo-router';
import React, { useCallback, useState } from 'react';
import { Platform, Pressable, ScrollView, Text, TextInput, View } from 'react-native';
import { KeyboardAvoidingView } from 'react-native-keyboard-controller';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { ApiError, createIssue } from '@/api/client';
import type { IssuePriority, IssueType } from '@/api/types';
import { IconButton, PrimaryButton } from '@/components/ui';
import { spacing, useTheme, type Theme } from '@/theme';

function Segmented<T extends string | number>({ options, value, onChange, disabled, t }: {
  options: { key: T; label: string }[];
  value: T;
  onChange: (v: T) => void;
  disabled?: boolean;
  t: Theme;
}) {
  return (
    <View style={{ flexDirection: 'row', gap: 8 }}>
      {options.map((o) => {
        const on = o.key === value;
        return (
          <Pressable
            key={String(o.key)}
            disabled={disabled}
            onPress={() => onChange(o.key)}
            style={({ pressed }) => [
              { flex: 1, height: 42, borderRadius: 12, alignItems: 'center', justifyContent: 'center', backgroundColor: on ? t.ac : t.bg2, borderWidth: 1, borderColor: on ? t.ac : t.line2 },
              pressed && !disabled && { opacity: 0.7 },
              disabled && { opacity: 0.5 },
            ]}
          >
            <Text style={{ fontSize: 14, fontWeight: '600', color: on ? t.acInk : t.tx2 }}>{o.label}</Text>
          </Pressable>
        );
      })}
    </View>
  );
}

export default function NewIssueScreen() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const router = useRouter();
  const { projectId } = useLocalSearchParams<{ projectId: string }>();

  const [type, setType] = useState<IssueType>('requirement');
  const [priority, setPriority] = useState<IssuePriority>(2);
  const [title, setTitle] = useState('');
  const [body, setBody] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  const isBug = type === 'bug';

  const submit = useCallback(async () => {
    setError('');
    if (!projectId) { setError('缺少项目信息'); return; }
    if (!title.trim()) { setError('请填写标题'); return; }
    if (!body.trim()) { setError(isBug ? '请描述问题现象和复现方式' : '请填写需求描述'); return; }
    setSubmitting(true);
    try {
      await createIssue(projectId, {
        type,
        title: title.trim(),
        requirement_document: body.trim(),
        priority,
      });
      router.back();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '创建失败，请重试');
    } finally {
      setSubmitting(false);
    }
  }, [body, isBug, priority, projectId, router, title, type]);

  const inputStyle = {
    backgroundColor: t.bg2,
    borderWidth: 1,
    borderColor: t.line2,
    borderRadius: 14,
    paddingHorizontal: 14,
    paddingVertical: Platform.OS === 'ios' ? 14 : 10,
    color: t.tx,
    fontSize: 15.5,
    ...t.shCard,
  } as const;

  return (
    <KeyboardAvoidingView style={{ flex: 1, backgroundColor: t.bg }} behavior="padding">
      <View style={{ paddingTop: insets.top + 6 }}>
        <View style={{ height: 52, flexDirection: 'row', alignItems: 'center', paddingHorizontal: 10 }}>
          <View style={{ width: 38 }} />
          <Text style={{ position: 'absolute', left: 56, right: 56, textAlign: 'center', fontSize: 16.5, fontWeight: '700', color: t.tx }}>新建需求 / Bug</Text>
          <View style={{ marginLeft: 'auto' }}>
            <IconButton icon="plus" onPress={() => router.back()} iconSize={24} sw={2} style={{ transform: [{ rotate: '45deg' }] }} />
          </View>
        </View>
      </View>

      <ScrollView contentContainerStyle={{ paddingHorizontal: spacing.pad, paddingTop: 8, paddingBottom: insets.bottom + 110 }} keyboardShouldPersistTaps="handled">
        <Text style={{ fontSize: 13, color: t.tx2, fontWeight: '600', marginBottom: 8 }}>类型</Text>
        <Segmented
          t={t}
          disabled={submitting}
          value={type}
          onChange={setType}
          options={[{ key: 'requirement' as IssueType, label: '需求' }, { key: 'bug' as IssueType, label: 'Bug' }]}
        />

        <Text style={{ fontSize: 13, color: t.tx2, fontWeight: '600', marginTop: 18, marginBottom: 8 }}>优先级</Text>
        <Segmented
          t={t}
          disabled={submitting}
          value={priority}
          onChange={setPriority}
          options={[{ key: 3 as IssuePriority, label: '高' }, { key: 2 as IssuePriority, label: '中' }, { key: 1 as IssuePriority, label: '低' }]}
        />

        <Text style={{ fontSize: 13, color: t.tx2, fontWeight: '600', marginTop: 18, marginBottom: 8 }}>标题</Text>
        <TextInput
          value={title}
          onChangeText={setTitle}
          placeholder={isBug ? '简述问题' : '简述需求'}
          placeholderTextColor={t.tx3}
          editable={!submitting}
          style={inputStyle}
        />

        <Text style={{ fontSize: 13, color: t.tx2, fontWeight: '600', marginTop: 18, marginBottom: 8 }}>
          {isBug ? '问题描述 / 复现方式' : '需求描述'}
        </Text>
        <TextInput
          value={body}
          onChangeText={setBody}
          placeholder={isBug ? '出现了什么问题？如何复现？' : '希望实现什么？验收标准是什么？'}
          placeholderTextColor={t.tx3}
          editable={!submitting}
          multiline
          textAlignVertical="top"
          style={[inputStyle, { minHeight: 160 }]}
        />

        {error ? <Text style={{ color: t.red, fontSize: 13, marginTop: 16 }}>{error}</Text> : null}
      </ScrollView>

      <View style={{ paddingHorizontal: spacing.pad, paddingTop: 12, paddingBottom: insets.bottom + 14, borderTopWidth: 1, borderColor: t.line, backgroundColor: t.bg }}>
        <PrimaryButton
          block
          icon={submitting ? undefined : 'check'}
          label={submitting ? '正在创建…' : '创建'}
          disabled={submitting || !title.trim() || !body.trim()}
          onPress={submit}
        />
      </View>
    </KeyboardAvoidingView>
  );
}

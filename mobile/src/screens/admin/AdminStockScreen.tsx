import React, { useMemo, useState } from 'react';
import { StyleSheet, Text, View, FlatList, TouchableOpacity, TextInput, Alert, ActivityIndicator, ScrollView, Modal } from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { apiClient } from '../../services/api';
import { asList } from '../../utils/lists';
import { useDataFetch } from '../../hooks/useDataFetch';
import { LoadingState, ErrorState, EmptyState } from '../../components/FetchStates';
import { color, font, fontWeight, spacing, radius } from '../../theme';

type ReconciliationRow = {
  officer_id: string;
  officer_name: string;
  product_id: string;
  product_name: string;
  allocated: number;
  trial_given: number;
  sold: number;
  other: number;
  on_hand: number;
};
type Product = { id: string; name: string; sku_code: string; is_active: boolean };
type SimpleUser = { id: string; full_name: string; employee_id?: string; role: string };
type LedgerRow = { id: string; product_name: string; officer_name: string; qty_delta: number; movement_type: string; remarks: string; created_at: string };

// The same quantities the web Issue Stock screen offers, in the same order
// (frontend/app/dashboard/stock/page.tsx QUANTITY_PRESETS). Requirement 3
// asks for identical functionality on web and mobile, so this list and the
// "Other…" escape hatch are deliberately kept in step: an admin who learns
// the dropdown on one device finds the same choices on the other.
//
// As on web, the presets cannot be the only option - the day somebody needs
// 137 units a fixed list would simply block them - so the last entry
// switches the row to free numeric entry.
const QUANTITY_PRESETS = [1, 2, 3, 4, 5, 10, 15, 20, 25, 30, 40, 50, 75, 100];

const TABS = ['issue', 'recon', 'ledger'] as const;
type TabKey = typeof TABS[number];
const TAB_LABEL: Record<TabKey, string> = { issue: 'Issue Stock', recon: 'Stock with Officers', ledger: 'History' };

// Closes the stock web/mobile gap: mobile could only view the
// reconciliation table (GET /stock/reconciliation); allocating stock
// (POST /stock/allocations) and the full movement ledger (GET /stock/
// ledger) only existed on web. The CSV bulk-upload path on web is left
// web-only (a file picker isn't a natural mobile pattern) but the exact
// same manual allocation form web itself provides alongside it is added
// here, which is the part that matters for "can I do my job from my
// phone".
export default function AdminStockScreen({ initialTab, hideTabs }: { initialTab?: TabKey; hideTabs?: boolean } = {}) {
  const [tab, setTab] = useState<TabKey>(initialTab ?? 'issue');

  // When the Stock section hosts this screen, its own tabs (Issue / With
  // Officers / History) are the section's tabs, so the inner strip is hidden
  // and the section tells us which one to show.
  React.useEffect(() => {
    if (initialTab) setTab(initialTab);
  }, [initialTab]);

  return (
    <View style={styles.container}>
      {!hideTabs && (
        <View style={styles.tabs}>
          {TABS.map((t) => (
            <TouchableOpacity key={t} style={[styles.tab, tab === t && styles.tabActive]} onPress={() => setTab(t)}>
              <Text style={[styles.tabText, tab === t && styles.tabTextActive]}>{TAB_LABEL[t]}</Text>
            </TouchableOpacity>
          ))}
        </View>
      )}
      {tab === 'issue' && <IssueStockTab />}
      {tab === 'recon' && <ReconTab />}
      {tab === 'ledger' && <LedgerTab />}
    </View>
  );
}

function IssueStockTab() {
  const [officerId, setOfficerId] = useState<string | null>(null);
  const [inputs, setInputs] = useState<Record<string, string>>({});
  const [submitting, setSubmitting] = useState(false);
  // Which product's quantity picker is open; null = none.
  const [pickerFor, setPickerFor] = useState<string | null>(null);
  // Products switched to free typing via "Other…", so a quantity outside
  // the preset list stays reachable. Mirrors the web page's customQty.
  const [customQty, setCustomQty] = useState<Record<string, boolean>>({});
  const [search, setSearch] = useState('');

  const { data: officers } = useDataFetch<SimpleUser[]>(
    async () => asList<SimpleUser>(await apiClient.request('/users?limit=200', 'GET', 'admin_action')),
    [],
    { refetchOnFocus: false }
  );
  const trackableOfficers = (officers ?? []).filter((u) => u.role === 'field_officer');

  const { data: products } = useDataFetch<Product[]>(
    () => apiClient.request('/admin/products', 'GET', 'admin_action'),
    [],
    { refetchOnFocus: false }
  );
  const activeProducts: Product[] = (Array.isArray(products) ? products : (products as any)?.items ?? [])
    .filter((p: Product) => p.is_active);

  // Instant search by name or SKU, the same two fields the web screen and
  // the mobile Products screen search on. Without it the product master's
  // 102 entries are a single unbroken scroll on a phone, and finding one
  // to allocate means thumbing past the rest.
  const visibleProducts = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return activeProducts;
    return activeProducts.filter(
      (p) => p.name.toLowerCase().includes(q) || (p.sku_code || '').toLowerCase().includes(q)
    );
  }, [activeProducts, search]);

  // What will actually be sent. Derived from `inputs` rather than tracked
  // separately, so the summary cannot drift from the payload.
  const picked = activeProducts
    .map((p) => ({ product: p, qty: parseFloat(inputs[p.id] || '0') }))
    .filter((r) => r.qty > 0 && !isNaN(r.qty));

  const officer = trackableOfficers.find((o) => o.id === officerId) ?? null;

  const setQty = (pid: string, value: string) =>
    setInputs((f) => {
      const next = { ...f };
      if (!value) delete next[pid];
      else next[pid] = value;
      return next;
    });

  const clearRow = (pid: string) => {
    setQty(pid, '');
    setCustomQty((c) => {
      const next = { ...c };
      delete next[pid];
      return next;
    });
  };

  const submit = async () => {
    if (!officerId) {
      Alert.alert('Select an Officer', 'Choose who this stock is for first.');
      return;
    }
    if (picked.length === 0) {
      Alert.alert('No Quantities', 'Choose a quantity for at least one product.');
      return;
    }
    setSubmitting(true);
    try {
      await apiClient.request('/stock/allocations', 'POST', 'admin_action', {
        allocations: picked.map((r) => ({
          product_id: r.product.id,
          quantity: r.qty,
          officer_id: officerId,
        })),
      });
      Alert.alert('Stock Issued', 'Allocation saved successfully.');
      setInputs({});
      setCustomQty({});
    } catch (err: any) {
      Alert.alert('Could Not Issue Stock', err?.message ?? 'Please try again.');
    } finally {
      setSubmitting(false);
    }
  };

  const pickerProduct = activeProducts.find((p) => p.id === pickerFor) ?? null;

  return (
    <ScrollView contentContainerStyle={{ padding: spacing.lg }} keyboardShouldPersistTaps="handled">
      <Text style={styles.sectionLabel}>Officer</Text>
      <ScrollView horizontal showsHorizontalScrollIndicator={false} style={{ marginBottom: spacing.md }}>
        {trackableOfficers.map((o) => (
          <TouchableOpacity
            key={o.id}
            style={[styles.chip, officerId === o.id && styles.chipActive]}
            onPress={() => setOfficerId(o.id)}
          >
            <Text style={[styles.chipText, officerId === o.id && styles.chipTextActive]}>{o.full_name}</Text>
          </TouchableOpacity>
        ))}
      </ScrollView>

      <Text style={styles.sectionLabel}>Quantity to Issue</Text>

      <View style={styles.searchWrap}>
        <Ionicons name="search-outline" size={18} color={color.textMuted} />
        <TextInput
          style={styles.searchInput}
          value={search}
          onChangeText={setSearch}
          placeholder="Search by name or SKU"
          placeholderTextColor={color.textMuted}
          autoCorrect={false}
          autoCapitalize="none"
          returnKeyType="search"
          accessibilityLabel="Search products to allocate"
        />
        {search.length > 0 && (
          <TouchableOpacity onPress={() => setSearch('')} accessibilityLabel="Clear search">
            <Ionicons name="close-circle" size={18} color={color.textMuted} />
          </TouchableOpacity>
        )}
      </View>

      {visibleProducts.length === 0 && (
        <Text style={styles.noMatch}>No product matches &quot;{search}&quot;.</Text>
      )}

      {visibleProducts.map((p: Product) => {
        const value = inputs[p.id] || '';
        return (
          <View key={p.id} style={styles.productRow}>
            <Text style={styles.productName} numberOfLines={2}>
              {p.name}
              {p.sku_code ? ` (${p.sku_code})` : ''}
            </Text>
            {customQty[p.id] ? (
              <View style={styles.qtyCustomWrap}>
                <TextInput
                  style={styles.qtyInput}
                  keyboardType="numeric"
                  value={value}
                  onChangeText={(v) => setQty(p.id, v)}
                  placeholder="0"
                  placeholderTextColor={color.textMuted}
                  autoFocus
                  accessibilityLabel={`Quantity for ${p.name}`}
                />
                <TouchableOpacity onPress={() => clearRow(p.id)} accessibilityLabel="Back to the quantity list">
                  <Text style={styles.qtyListLink}>list</Text>
                </TouchableOpacity>
              </View>
            ) : (
              <TouchableOpacity
                style={[styles.qtySelect, value ? styles.qtySelectFilled : null]}
                onPress={() => setPickerFor(p.id)}
                accessibilityLabel={`Choose quantity for ${p.name}`}
              >
                <Text style={value ? styles.qtySelectText : styles.qtySelectPlaceholder}>
                  {value || '—'}
                </Text>
                <Ionicons name="chevron-down" size={14} color={color.textMuted} />
              </TouchableOpacity>
            )}
          </View>
        );
      })}

      {/* ---- Allocation summary, before anything is submitted ---- */}
      <View style={styles.summaryCard}>
        <Text style={styles.summaryTitle}>Allocation Summary</Text>
        <Text style={styles.summaryOfficer}>
          Officer: <Text style={styles.summaryStrong}>{officer ? officer.full_name : 'not selected'}</Text>
        </Text>
        {picked.length === 0 ? (
          <Text style={styles.summaryEmpty}>
            No products selected yet. Choose a quantity next to a product.
          </Text>
        ) : (
          <>
            {picked.map((r) => (
              <View key={r.product.id} style={styles.summaryRow}>
                <Text style={styles.summaryName} numberOfLines={1}>{r.product.name}</Text>
                {/* Unit is "Nos." throughout the product master, and the
                    requirement asks for Product | Quantity | Unit. */}
                <Text style={styles.summaryQty}>{r.qty} Nos.</Text>
                <TouchableOpacity onPress={() => clearRow(r.product.id)} accessibilityLabel={`Remove ${r.product.name}`}>
                  <Ionicons name="close" size={16} color={color.textMuted} />
                </TouchableOpacity>
              </View>
            ))}
            <Text style={styles.summaryCount}>
              {picked.length} product{picked.length === 1 ? '' : 's'} selected
            </Text>
          </>
        )}
      </View>

      <TouchableOpacity style={styles.submitBtn} disabled={submitting} onPress={submit}>
        {submitting ? <ActivityIndicator color={color.white} size="small" /> : <Text style={styles.submitBtnText}>Submit Allocation</Text>}
      </TouchableOpacity>

      {/* React Native has no <select>; this is the same list of choices the
          web dropdown offers, as a sheet. */}
      <Modal
        visible={pickerFor !== null}
        transparent
        animationType="slide"
        onRequestClose={() => setPickerFor(null)}
      >
        <TouchableOpacity style={styles.pickerBackdrop} activeOpacity={1} onPress={() => setPickerFor(null)}>
          {/* The sheet swallows its own taps. Without this, a touch on the
              sheet's title or padding bubbles up to the backdrop above and
              closes the picker the moment you try to scroll it. */}
          <TouchableOpacity style={styles.pickerSheet} activeOpacity={1} onPress={() => {}}>
            <Text style={styles.pickerTitle} numberOfLines={2}>
              {pickerProduct ? pickerProduct.name : 'Quantity'}
            </Text>
            <ScrollView style={{ maxHeight: 320 }}>
              <TouchableOpacity
                style={styles.pickerOption}
                onPress={() => {
                  if (pickerFor) clearRow(pickerFor);
                  setPickerFor(null);
                }}
              >
                <Text style={styles.pickerOptionMuted}>— (none)</Text>
              </TouchableOpacity>
              {QUANTITY_PRESETS.map((q) => (
                <TouchableOpacity
                  key={q}
                  style={styles.pickerOption}
                  onPress={() => {
                    if (pickerFor) setQty(pickerFor, String(q));
                    setPickerFor(null);
                  }}
                >
                  <Text style={styles.pickerOptionText}>{q}</Text>
                </TouchableOpacity>
              ))}
              <TouchableOpacity
                style={styles.pickerOption}
                onPress={() => {
                  if (pickerFor) setCustomQty((c) => ({ ...c, [pickerFor]: true }));
                  setPickerFor(null);
                }}
              >
                <Text style={styles.pickerOptionText}>Other…</Text>
              </TouchableOpacity>
            </ScrollView>
          </TouchableOpacity>
        </TouchableOpacity>
      </Modal>
    </ScrollView>
  );
}

function ReconTab() {
  const { data, loading, error, retry } = useDataFetch<ReconciliationRow[]>(
    () => apiClient.request('/stock/reconciliation', 'GET', 'admin_action'),
    []
  );

  if (loading) return <LoadingState />;
  if (error) return <ErrorState message={error} onRetry={retry} />;
  if (!data || data.length === 0) return <EmptyState message="No stock has been allocated to any officer yet." />;

  return (
    <FlatList
      data={data}
      keyExtractor={(r) => `${r.officer_id}-${r.product_id}`}
      contentContainerStyle={{ padding: spacing.lg }}
      renderItem={({ item }) => (
        <View style={styles.card}>
          <Text style={styles.name}>{item.officer_name}</Text>
          <Text style={styles.product}>{item.product_name}</Text>
          <View style={styles.row}>
            <Metric label="Allocated" value={item.allocated} />
            <Metric label="Given (trial)" value={item.trial_given} />
            <Metric label="Sold" value={item.sold} />
          </View>
          <View style={styles.onHandRow}>
            <Text style={styles.onHandLabel}>On Hand</Text>
            <Text style={[styles.onHandValue, { color: item.on_hand < 0 ? color.error : color.primary }]}>{item.on_hand}</Text>
          </View>
        </View>
      )}
    />
  );
}

function LedgerTab() {
  const { data, loading, error, retry } = useDataFetch<LedgerRow[]>(
    () => apiClient.request('/stock/ledger?limit=200', 'GET', 'admin_action'),
    []
  );

  if (loading) return <LoadingState />;
  if (error) return <ErrorState message={error} onRetry={retry} />;
  if (!data || data.length === 0) return <EmptyState message="No stock movements recorded yet." />;

  return (
    <FlatList
      data={data}
      keyExtractor={(r) => r.id}
      contentContainerStyle={{ padding: spacing.lg }}
      renderItem={({ item }) => (
        <View style={styles.ledgerRow}>
          <Text style={styles.name}>{item.officer_name}</Text>
          <Text style={styles.product}>{item.product_name} · {item.movement_type.replace('_', ' ')}</Text>
          <View style={styles.ledgerMetaRow}>
            <Text style={[styles.ledgerQty, { color: item.qty_delta < 0 ? color.error : color.success }]}>
              {item.qty_delta > 0 ? '+' : ''}{item.qty_delta}
            </Text>
            <Text style={styles.ledgerDate}>{new Date(item.created_at).toLocaleDateString()}</Text>
          </View>
          {!!item.remarks && <Text style={styles.ledgerRemarks}>{item.remarks}</Text>}
        </View>
      )}
    />
  );
}

function Metric({ label, value }: { label: string; value: number }) {
  return (
    <View style={{ flex: 1 }}>
      <Text style={styles.metricValue}>{value}</Text>
      <Text style={styles.metricLabel}>{label}</Text>
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1, backgroundColor: color.screenBg },
  tabs: {
    flexDirection: 'row',
    backgroundColor: color.cardBg,
    margin: spacing.lg,
    borderRadius: radius.sm,
    overflow: 'hidden',
    borderWidth: 1,
    borderColor: color.border,
  },
  tab: { flex: 1, paddingVertical: spacing.md, alignItems: 'center' },
  tabActive: { backgroundColor: color.primary },
  tabText: { fontSize: font.caption, fontWeight: fontWeight.semibold, color: color.textSecondary },
  tabTextActive: { color: color.white },
  sectionLabel: { fontSize: font.caption, fontWeight: fontWeight.semibold, color: color.textSecondary, marginBottom: spacing.sm },
  chip: {
    paddingVertical: spacing.sm,
    paddingHorizontal: spacing.lg,
    borderRadius: radius.pill,
    backgroundColor: color.cardBg,
    borderWidth: 1,
    borderColor: color.border,
    marginRight: spacing.sm,
  },
  chipActive: { backgroundColor: color.primary, borderColor: color.primary },
  chipText: { fontSize: font.caption, fontWeight: fontWeight.semibold, color: color.textPrimary },
  chipTextActive: { color: color.white },
  productRow: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
    backgroundColor: color.cardBg,
    borderRadius: radius.sm,
    borderWidth: 1,
    borderColor: color.border,
    padding: spacing.md,
    marginBottom: spacing.sm,
  },
  productName: { flex: 1, fontSize: font.body, color: color.textPrimary },
  qtyInput: { width: 72, borderWidth: 1, borderColor: color.border, borderRadius: radius.sm, padding: spacing.sm, textAlign: 'center', color: color.textPrimary },
  qtyCustomWrap: { flexDirection: 'row', alignItems: 'center', gap: spacing.xs },
  qtyListLink: { fontSize: font.caption, color: color.primary, fontWeight: fontWeight.semibold },
  qtySelect: {
    flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between',
    width: 86, paddingVertical: spacing.sm, paddingHorizontal: spacing.sm,
    borderWidth: 1, borderColor: color.border, borderRadius: radius.sm,
  },
  qtySelectFilled: { borderColor: color.primary },
  qtySelectText: { fontSize: font.body, fontWeight: fontWeight.semibold, color: color.textPrimary },
  qtySelectPlaceholder: { fontSize: font.body, color: color.textMuted },
  searchWrap: {
    flexDirection: 'row', alignItems: 'center', gap: spacing.sm,
    borderWidth: 1, borderColor: color.border, borderRadius: radius.sm,
    paddingHorizontal: spacing.md, marginBottom: spacing.md,
  },
  searchInput: { flex: 1, paddingVertical: spacing.sm, fontSize: font.body, color: color.textPrimary },
  noMatch: { textAlign: 'center', color: color.textMuted, paddingVertical: spacing.lg, fontStyle: 'italic' },
  summaryCard: {
    borderWidth: 1, borderColor: color.border, borderRadius: radius.sm,
    padding: spacing.md, marginTop: spacing.lg, backgroundColor: color.cardBg,
  },
  summaryTitle: { fontSize: font.body, fontWeight: fontWeight.bold, color: color.textPrimary, marginBottom: spacing.xs },
  summaryOfficer: { fontSize: font.caption, color: color.textSecondary, marginBottom: spacing.sm },
  summaryStrong: { fontWeight: fontWeight.bold, color: color.textPrimary },
  summaryEmpty: { fontSize: font.caption, color: color.textMuted, fontStyle: 'italic' },
  summaryRow: {
    flexDirection: 'row', alignItems: 'center', gap: spacing.sm,
    paddingVertical: spacing.sm, borderTopWidth: 1, borderTopColor: color.border,
  },
  summaryName: { flex: 1, fontSize: font.caption, color: color.textPrimary },
  summaryQty: { fontSize: font.caption, fontWeight: fontWeight.bold, color: color.textPrimary },
  summaryCount: { fontSize: font.caption, color: color.textMuted, marginTop: spacing.sm },
  pickerBackdrop: { flex: 1, backgroundColor: 'rgba(0,0,0,0.4)', justifyContent: 'flex-end' },
  pickerSheet: {
    backgroundColor: color.white, borderTopLeftRadius: radius.lg, borderTopRightRadius: radius.lg,
    padding: spacing.lg, paddingBottom: spacing.xl,
  },
  pickerTitle: { fontSize: font.body, fontWeight: fontWeight.bold, color: color.textPrimary, marginBottom: spacing.md },
  pickerOption: { paddingVertical: spacing.md, borderBottomWidth: 1, borderBottomColor: color.border },
  pickerOptionText: { fontSize: font.body, color: color.textPrimary, textAlign: 'center' },
  pickerOptionMuted: { fontSize: font.body, color: color.textMuted, textAlign: 'center' },
  submitBtn: { backgroundColor: color.primary, paddingVertical: spacing.md, borderRadius: radius.sm, alignItems: 'center', marginTop: spacing.lg },
  submitBtnText: { color: color.white, fontWeight: fontWeight.bold },
  card: {
    backgroundColor: color.cardBg,
    borderRadius: radius.md,
    borderWidth: 1,
    borderColor: color.border,
    padding: spacing.lg,
    marginBottom: spacing.md,
  },
  name: { fontSize: font.subtitle, fontWeight: fontWeight.bold, color: color.textPrimary },
  product: { fontSize: font.caption, color: color.textSecondary, marginTop: 2, marginBottom: spacing.sm },
  row: { flexDirection: 'row', marginTop: spacing.sm },
  metricValue: { fontSize: font.title, fontWeight: fontWeight.bold, color: color.textPrimary },
  metricLabel: { fontSize: font.caption, color: color.textSecondary },
  onHandRow: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
    marginTop: spacing.md,
    paddingTop: spacing.sm,
    borderTopWidth: 1,
    borderTopColor: color.borderLight,
  },
  onHandLabel: { fontSize: font.body, fontWeight: fontWeight.semibold, color: color.textSecondary },
  onHandValue: { fontSize: font.title, fontWeight: fontWeight.bold },
  ledgerRow: {
    backgroundColor: color.cardBg,
    borderRadius: radius.md,
    borderWidth: 1,
    borderColor: color.border,
    padding: spacing.lg,
    marginBottom: spacing.md,
  },
  ledgerMetaRow: { flexDirection: 'row', justifyContent: 'space-between', marginTop: spacing.sm },
  ledgerQty: { fontSize: font.subtitle, fontWeight: fontWeight.bold },
  ledgerDate: { fontSize: font.caption, color: color.textSecondary },
  ledgerRemarks: { fontSize: font.caption, color: color.textSecondary, marginTop: spacing.sm, fontStyle: 'italic' },
});

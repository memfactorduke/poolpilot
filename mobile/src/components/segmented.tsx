import Segmented from '@react-native-segmented-control/segmented-control';
import * as Haptics from 'expo-haptics';
import type { ComponentType } from 'react';

// The package types it as a class React 19's JSX types don't accept; it renders fine.
const NativeSegmentedControl = Segmented as unknown as ComponentType<Record<string, unknown>>;

export default function SegmentedControl({ values, selectedIndex, onChange, testID }: {
  values: string[]; selectedIndex: number; onChange: (index: number) => void; testID?: string;
}) {
  return (
    <NativeSegmentedControl values={values} selectedIndex={selectedIndex} testID={testID} style={{ height: 34 }}
      onChange={(event: { nativeEvent: { selectedSegmentIndex: number } }) => {
        Haptics.selectionAsync().catch(() => {});
        onChange(event.nativeEvent.selectedSegmentIndex);
      }} />
  );
}

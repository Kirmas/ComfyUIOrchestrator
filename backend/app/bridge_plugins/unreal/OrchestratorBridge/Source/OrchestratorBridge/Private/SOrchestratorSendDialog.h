#pragma once

#include "CoreMinimal.h"
#include "AssetRegistry/AssetData.h"
#include "Widgets/SCompoundWidget.h"

class FOrchestratorConnection;
class ITableRow;
class SEditableTextBox;
class STableViewBase;
class STextComboBox;
class SWindow;
template <typename ItemType>
class STreeView;

/**
 * "Send to Orchestrator": pick a project and one of its graphs (hierarchical tree
 * with filter and persisted last selection), choose whether to also place the asset
 * as a cell (a new row at the bottom of that graph), and send.
 */
class SOrchestratorSendDialog : public SCompoundWidget
{
public:
	SLATE_BEGIN_ARGS(SOrchestratorSendDialog) {}
		SLATE_ARGUMENT(TArray<FAssetData>, Assets)
		SLATE_ARGUMENT(TSharedPtr<FOrchestratorConnection>, Connection)
		SLATE_ARGUMENT(TWeakPtr<SWindow>, Window)
	SLATE_END_ARGS()

	void Construct(const FArguments& InArgs);

	static void Open(const TArray<FAssetData>& Assets, TSharedPtr<FOrchestratorConnection> Connection);

private:
	struct FGraphNode
	{
		FString Id;        // empty = Main
		FString ParentId;  // empty = Main (or direct child of Main when Depth == 1)
		FString Name;
		FString Path;
		int32 Depth = 0;
		TArray<TSharedPtr<FGraphNode>> Children;
		TWeakPtr<FGraphNode> Parent;
	};
	struct FProject
	{
		FString Id;
		FString Name;
		TArray<TSharedPtr<FGraphNode>> AllNodes;
		TSharedPtr<FGraphNode> Root;
	};

	void LoadTargets();
	void OnProjectChanged(TSharedPtr<FString> Item, ESelectInfo::Type);
	void OnFilterChanged(const FText& NewText);
	void RebuildVisibleTree(const FString& DesiredGraphId);
	void SaveSelection(const FString& ProjectId, const FString& GraphId) const;
	FString TargetPathText() const;

	TSharedRef<ITableRow> OnGenerateGraphRow(TSharedPtr<FGraphNode> Item, const TSharedRef<STableViewBase>& OwnerTable);
	void OnGetGraphChildren(TSharedPtr<FGraphNode> Item, TArray<TSharedPtr<FGraphNode>>& OutChildren);
	void OnGraphSelectionChanged(TSharedPtr<FGraphNode> Item, ESelectInfo::Type SelectInfo);

	FReply OnSend();
	FReply OnCancel();
	void SendNext();
	void SetStatus(const FString& Text);
	bool ExportOne(UObject* Object, FString& OutPath, FString& OutMime, FString& OutError) const;

	TArray<FAssetData> Assets;
	TSharedPtr<FOrchestratorConnection> Connection;
	TWeakPtr<SWindow> Window;

	TArray<FProject> Projects;
	TArray<TSharedPtr<FString>> ProjectOptions;
	TSharedPtr<STextComboBox> ProjectCombo;
	TSharedPtr<SEditableTextBox> FilterBox;
	TSharedPtr<STreeView<TSharedPtr<FGraphNode>>> GraphTree;

	TArray<TSharedPtr<FGraphNode>> VisibleRoots;
	TSharedPtr<FGraphNode> SelectedGraph;
	FString ActiveProjectId;
	FString FilterText;
	bool bRestoringSelection = false;

	bool bPlace = true;
	bool bSourceGeometry = true;
	bool bBusy = false;
	FString Status;

	// sending state
	int32 NextIndex = 0;
	int32 Sent = 0;
	TArray<FString> Errors;
	FString SendProjectId;
	FString SendGraphId;
};

#include "SOrchestratorSendDialog.h"

#include "OrchestratorBridgeSettings.h"
#include "OrchestratorConnection.h"
#include "OrchestratorUtils.h"

#include "Animation/AnimSequence.h"
#include "AssetExportTask.h"
#include "Dom/JsonObject.h"
#include "Engine/SkeletalMesh.h"
#include "Engine/StaticMesh.h"
#include "Engine/Texture.h"
#include "Exporters/Exporter.h"
#include "Exporters/FbxExportOption.h"
#include "GroomAsset.h"
#include "HairAttributes.h"
#include "HairDescription.h"
#include "Options/GLTFExportOptions.h"
#include "Framework/Application/SlateApplication.h"
#include "HAL/FileManager.h"
#include "HAL/IConsoleManager.h"
#include "Materials/Material.h"
#include "Materials/MaterialInstance.h"
#include "Interfaces/IHttpResponse.h"
#include "Misc/EngineVersion.h"
#include "Misc/FileHelper.h"
#include "Misc/Paths.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "Widgets/Input/SButton.h"
#include "Widgets/Input/SCheckBox.h"
#include "Widgets/Input/SEditableTextBox.h"
#include "Widgets/Input/STextComboBox.h"
#include "Widgets/Layout/SBorder.h"
#include "Widgets/Layout/SBox.h"
#include "Widgets/SBoxPanel.h"
#include "Widgets/SWindow.h"
#include "Widgets/Text/STextBlock.h"
#include "Widgets/Views/STableRow.h"
#include "Widgets/Views/STreeView.h"

#define LOCTEXT_NAMESPACE "OrchestratorBridge"

static TMap<FString, FString> GSessionGraphByProject;
static bool GSessionInit = false;
static bool GSessionPlace = true;
static bool GSessionSource = true;

void SOrchestratorSendDialog::Open(const TArray<FAssetData>& InAssets, TSharedPtr<FOrchestratorConnection> InConnection)
{
	TSharedRef<SWindow> Win = SNew(SWindow)
		.Title(LOCTEXT("SendTitle", "Send to Orchestrator"))
		.SizingRule(ESizingRule::Autosized)
		.SupportsMaximize(false)
		.SupportsMinimize(false);
	Win->SetContent(SNew(SOrchestratorSendDialog).Assets(InAssets).Connection(InConnection).Window(Win));
	FSlateApplication::Get().AddWindow(Win);
}

void SOrchestratorSendDialog::Construct(const FArguments& InArgs)
{
	Assets = InArgs._Assets;
	Connection = InArgs._Connection;
	Window = InArgs._Window;
	if (!GSessionInit)
	{
		GSessionInit = true;
		GSessionPlace = GetDefault<UOrchestratorBridgeSettings>()->bPlaceAsCellByDefault;
		GSessionSource = true;
	}
	bPlace = GSessionPlace;
	bSourceGeometry = GSessionSource;

	FString Names;
	for (int32 i = 0; i < Assets.Num() && i < 6; ++i)
	{
		Names += (i ? TEXT(", ") : TEXT("")) + Assets[i].AssetName.ToString();
	}
	if (Assets.Num() > 6)
	{
		Names += FString::Printf(TEXT(" ... (+%d)"), Assets.Num() - 6);
	}

	ChildSlot
	[
		SNew(SBox).MinDesiredWidth(460.f).Padding(12.f)
		[
			SNew(SVerticalBox)
			+ SVerticalBox::Slot().AutoHeight().Padding(0, 0, 0, 8)
			[
				SNew(STextBlock).Text(FText::FromString(Names)).AutoWrapText(true)
			]
			+ SVerticalBox::Slot().AutoHeight().Padding(0, 2)
			[
				SNew(STextBlock).Text(LOCTEXT("Project", "Project"))
			]
			+ SVerticalBox::Slot().AutoHeight().Padding(0, 2)
			[
				SAssignNew(ProjectCombo, STextComboBox)
				.OptionsSource(&ProjectOptions)
				.OnSelectionChanged(this, &SOrchestratorSendDialog::OnProjectChanged)
			]
			+ SVerticalBox::Slot().AutoHeight().Padding(0, 6, 0, 2)
			[
				SNew(STextBlock).Text(LOCTEXT("Graph", "Container / Graph"))
			]
			+ SVerticalBox::Slot().AutoHeight().Padding(0, 2)
			[
				SAssignNew(FilterBox, SEditableTextBox)
				.HintText(LOCTEXT("FilterHint", "Filter containers..."))
				.OnTextChanged(this, &SOrchestratorSendDialog::OnFilterChanged)
			]
			+ SVerticalBox::Slot().AutoHeight().Padding(0, 4, 0, 2)
			[
				SNew(SBorder)
				.Padding(2.f)
				[
					SNew(SBox).MinDesiredHeight(200.f).MaxDesiredHeight(320.f)
					[
						SAssignNew(GraphTree, STreeView<TSharedPtr<FGraphNode>>)
						.TreeItemsSource(&VisibleRoots)
						.SelectionMode(ESelectionMode::Single)
						.OnGenerateRow(this, &SOrchestratorSendDialog::OnGenerateGraphRow)
						.OnGetChildren(this, &SOrchestratorSendDialog::OnGetGraphChildren)
						.OnSelectionChanged(this, &SOrchestratorSendDialog::OnGraphSelectionChanged)
					]
				]
			]
			+ SVerticalBox::Slot().AutoHeight().Padding(0, 2, 0, 4)
			[
				SNew(STextBlock)
				.Text_Lambda([this]() { return FText::FromString(TargetPathText()); })
				.AutoWrapText(true)
			]
			+ SVerticalBox::Slot().AutoHeight().Padding(0, 6)
			[
				SNew(SCheckBox)
				.IsChecked_Lambda([this]() { return bPlace ? ECheckBoxState::Checked : ECheckBoxState::Unchecked; })
				.OnCheckStateChanged_Lambda([this](ECheckBoxState S) { bPlace = S == ECheckBoxState::Checked; GSessionPlace = bPlace; })
				[
					SNew(STextBlock).Text(LOCTEXT("Place", "Also place as a cell (new row in the graph)"))
				]
			]
			+ SVerticalBox::Slot().AutoHeight().Padding(0, 0, 0, 8)
			[
				SNew(SCheckBox)
				.IsChecked_Lambda([this]() { return bSourceGeometry ? ECheckBoxState::Checked : ECheckBoxState::Unchecked; })
				.OnCheckStateChanged_Lambda([this](ECheckBoxState S) { bSourceGeometry = S == ECheckBoxState::Checked; GSessionSource = bSourceGeometry; })
				.ToolTipText(LOCTEXT("SourceTip", "Static meshes only. On: the full source geometry (a Nanite mesh can be millions of triangles -- a heavy file). Off: the render mesh (for Nanite, its light fallback). Skeletal meshes and animations always go with their skin."))
				[
					SNew(STextBlock).Text(LOCTEXT("Source", "Full source geometry (not the Nanite fallback)"))
				]
			]
			+ SVerticalBox::Slot().AutoHeight().Padding(0, 4)
			[
				SNew(STextBlock).Text_Lambda([this]() { return FText::FromString(Status); }).AutoWrapText(true)
			]
			+ SVerticalBox::Slot().AutoHeight().HAlign(HAlign_Right).Padding(0, 8, 0, 0)
			[
				SNew(SHorizontalBox)
				+ SHorizontalBox::Slot().AutoWidth().Padding(4, 0)
				[
					SNew(SButton)
					.Text(LOCTEXT("Send", "Send"))
					.IsEnabled_Lambda([this]() { return !bBusy && Projects.Num() > 0; })
					.OnClicked(this, &SOrchestratorSendDialog::OnSend)
				]
				+ SHorizontalBox::Slot().AutoWidth().Padding(4, 0)
				[
					SNew(SButton)
					.Text(LOCTEXT("Close", "Close"))
					.OnClicked(this, &SOrchestratorSendDialog::OnCancel)
				]
			]
		]
	];

	LoadTargets();
}

void SOrchestratorSendDialog::SetStatus(const FString& Text)
{
	Status = Text;
}

void SOrchestratorSendDialog::LoadTargets()
{
	bBusy = true;
	SetStatus(TEXT("Loading projects..."));
	TWeakPtr<SOrchestratorSendDialog> Weak = StaticCastSharedRef<SOrchestratorSendDialog>(AsShared());
	TSharedRef<IHttpRequest, ESPMode::ThreadSafe> Req = Connection->NewRequest(TEXT("GET"), TEXT("/api/bridge/device/targets"));
	Req->OnProcessRequestComplete().BindLambda([Weak](FHttpRequestPtr, FHttpResponsePtr Resp, bool bOk)
	{
		TSharedPtr<SOrchestratorSendDialog> Self = Weak.Pin();
		if (!Self.IsValid())
		{
			return;
		}
		Self->bBusy = false;
		if (!bOk || !Resp.IsValid() || Resp->GetResponseCode() != 200)
		{
			const int32 Code = Resp.IsValid() ? Resp->GetResponseCode() : 0;
			Self->SetStatus(Code == 401
				? FString(TEXT("This editor isn't paired (or its key expired): Tools > Orchestrator Bridge > Connect / Pair."))
				: FString::Printf(TEXT("Couldn't reach the orchestrator (%d). Check Project Settings > Plugins > Orchestrator Bridge."), Code));
			return;
		}
		TArray<TSharedPtr<FJsonValue>> List;
		TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(Resp->GetContentAsString());
		if (!FJsonSerializer::Deserialize(Reader, List))
		{
			Self->SetStatus(TEXT("Unexpected answer from the orchestrator"));
			return;
		}
		Self->Projects.Reset();
		Self->ProjectOptions.Reset();
		for (const TSharedPtr<FJsonValue>& V : List)
		{
			const TSharedPtr<FJsonObject> P = V->AsObject();
			if (!P.IsValid())
			{
				continue;
			}
			FProject Project;
			Project.Id = P->GetStringField(TEXT("id"));
			Project.Name = P->GetStringField(TEXT("name"));
			const TArray<TSharedPtr<FJsonValue>>* Graphs = nullptr;
			TMap<FString, TSharedPtr<FGraphNode>> NodesById;
			if (P->TryGetArrayField(TEXT("graphs"), Graphs))
			{
				for (const TSharedPtr<FJsonValue>& G : *Graphs)
				{
					const TSharedPtr<FJsonObject> GO = G->AsObject();
					if (!GO.IsValid())
					{
						continue;
					}
					TSharedPtr<FGraphNode> Node = MakeShared<FGraphNode>();
					GO->TryGetStringField(TEXT("id"), Node->Id);  // null -> stays empty = main
					GO->TryGetStringField(TEXT("parent_id"), Node->ParentId);
					Node->Name = GO->GetStringField(TEXT("name"));
					if (!GO->TryGetStringField(TEXT("path"), Node->Path) || Node->Path.IsEmpty())
					{
						Node->Path = Node->Name;
					}
					double DepthVal = 0.0;
					if (GO->TryGetNumberField(TEXT("depth"), DepthVal))
					{
						Node->Depth = static_cast<int32>(DepthVal);
					}
					if (Node->Id.IsEmpty())
					{
						Project.Root = Node;
					}
					else
					{
						NodesById.Add(Node->Id, Node);
					}
					Project.AllNodes.Add(Node);
				}
			}
			if (!Project.Root.IsValid())
			{
				Project.Root = MakeShared<FGraphNode>();
				Project.Root->Name = TEXT("Main");
				Project.Root->Path = TEXT("Main");
				Project.AllNodes.Insert(Project.Root, 0);
			}
			for (const TSharedPtr<FGraphNode>& Node : Project.AllNodes)
			{
				if (Node == Project.Root)
				{
					continue;
				}
				TSharedPtr<FGraphNode> Parent = Project.Root;
				if (!Node->ParentId.IsEmpty())
				{
					if (TSharedPtr<FGraphNode>* Found = NodesById.Find(Node->ParentId))
					{
						Parent = *Found;
					}
				}
				Node->Parent = Parent;
				Parent->Children.Add(Node);
			}
			Self->ProjectOptions.Add(MakeShared<FString>(Project.Name));
			Self->Projects.Add(MoveTemp(Project));
		}
		Self->ProjectCombo->RefreshOptions();
		if (Self->ProjectOptions.Num() > 0)
		{
			const FString& LastProjectId = GetDefault<UOrchestratorBridgeSettings>()->LastProjectId;
			int32 PickedIdx = 0;
			for (int32 i = 0; i < Self->Projects.Num(); ++i)
			{
				if (Self->Projects[i].Id == LastProjectId)
				{
					PickedIdx = i;
					break;
				}
			}
			Self->ProjectCombo->SetSelectedItem(Self->ProjectOptions[PickedIdx]);
			Self->SetStatus(TEXT(""));
		}
		else
		{
			Self->SetStatus(TEXT("The orchestrator has no projects yet"));
		}
	});
	Req->ProcessRequest();
}

void SOrchestratorSendDialog::SaveSelection(const FString& ProjectId, const FString& GraphId) const
{
	if (!ProjectId.IsEmpty())
	{
		GSessionGraphByProject.Add(ProjectId, GraphId);
		UOrchestratorBridgeSettings* Settings = GetMutableDefault<UOrchestratorBridgeSettings>();
		if (Settings->LastProjectId != ProjectId || Settings->LastGraphId != GraphId)
		{
			Settings->LastProjectId = ProjectId;
			Settings->LastGraphId = GraphId;
			Settings->SaveConfig();
		}
	}
}

FString SOrchestratorSendDialog::TargetPathText() const
{
	if (SelectedGraph.IsValid())
	{
		return TEXT("Target: ") + SelectedGraph->Path;
	}
	return TEXT("Target: Main");
}

void SOrchestratorSendDialog::RebuildVisibleTree(const FString& DesiredGraphId)
{
	VisibleRoots.Reset();
	const int32 Index = ProjectOptions.IndexOfByKey(ProjectCombo->GetSelectedItem());
	if (!Projects.IsValidIndex(Index))
	{
		SelectedGraph.Reset();
		if (GraphTree.IsValid())
		{
			GraphTree->RequestTreeRefresh();
		}
		return;
	}

	const FProject& Project = Projects[Index];
	const FString Trimmed = FilterText.TrimStartAndEnd();
	if (!Trimmed.IsEmpty())
	{
		for (const TSharedPtr<FGraphNode>& Node : Project.AllNodes)
		{
			if (Node->Name.Contains(Trimmed) || Node->Path.Contains(Trimmed))
			{
				VisibleRoots.Add(Node);
			}
		}
	}
	else if (Project.Root.IsValid())
	{
		VisibleRoots.Add(Project.Root);
	}

	TSharedPtr<FGraphNode> Picked = Project.Root;
	if (!DesiredGraphId.IsEmpty())
	{
		for (const TSharedPtr<FGraphNode>& Node : Project.AllNodes)
		{
			if (Node->Id == DesiredGraphId)
			{
				Picked = Node;
				break;
			}
		}
	}
	SelectedGraph = Picked;

	if (GraphTree.IsValid())
	{
		bRestoringSelection = true;
		if (Trimmed.IsEmpty())
		{
			if (Project.Root.IsValid())
			{
				GraphTree->SetItemExpansion(Project.Root, true);
			}
			for (TSharedPtr<FGraphNode> Anc = Picked.IsValid() ? Picked->Parent.Pin() : nullptr; Anc.IsValid(); Anc = Anc->Parent.Pin())
			{
				GraphTree->SetItemExpansion(Anc, true);
			}
		}
		GraphTree->RequestTreeRefresh();
		if (Picked.IsValid() && (Trimmed.IsEmpty() || VisibleRoots.Contains(Picked)))
		{
			GraphTree->SetSelection(Picked);
			GraphTree->RequestScrollIntoView(Picked);
		}
		bRestoringSelection = false;
	}
}

void SOrchestratorSendDialog::OnProjectChanged(TSharedPtr<FString> Item, ESelectInfo::Type)
{
	const int32 Index = ProjectOptions.IndexOfByKey(Item);
	if (!Projects.IsValidIndex(Index))
	{
		ActiveProjectId.Reset();
		RebuildVisibleTree(FString());
		return;
	}
	ActiveProjectId = Projects[Index].Id;
	FString DesiredGraphId;
	if (const FString* SessionGraph = GSessionGraphByProject.Find(ActiveProjectId))
	{
		DesiredGraphId = *SessionGraph;
	}
	else
	{
		const UOrchestratorBridgeSettings* Settings = GetDefault<UOrchestratorBridgeSettings>();
		if (Settings->LastProjectId == ActiveProjectId)
		{
			DesiredGraphId = Settings->LastGraphId;
		}
	}
	RebuildVisibleTree(DesiredGraphId);
	SaveSelection(ActiveProjectId, SelectedGraph.IsValid() ? SelectedGraph->Id : FString());
}

void SOrchestratorSendDialog::OnFilterChanged(const FText& NewText)
{
	FilterText = NewText.ToString();
	RebuildVisibleTree(SelectedGraph.IsValid() ? SelectedGraph->Id : FString());
}

TSharedRef<ITableRow> SOrchestratorSendDialog::OnGenerateGraphRow(TSharedPtr<FGraphNode> Item, const TSharedRef<STableViewBase>& OwnerTable)
{
	const bool bFiltering = !FilterText.TrimStartAndEnd().IsEmpty();
	const FString Label = bFiltering ? Item->Path : Item->Name;
	return SNew(STableRow<TSharedPtr<FGraphNode>>, OwnerTable)
	[
		SNew(SHorizontalBox)
		+ SHorizontalBox::Slot().AutoWidth().VAlign(VAlign_Center).Padding(2.f, 3.f)
		[
			SNew(STextBlock).Text(FText::FromString(Label))
		]
	];
}

void SOrchestratorSendDialog::OnGetGraphChildren(TSharedPtr<FGraphNode> Item, TArray<TSharedPtr<FGraphNode>>& OutChildren)
{
	if (FilterText.TrimStartAndEnd().IsEmpty() && Item.IsValid())
	{
		OutChildren = Item->Children;
	}
}

void SOrchestratorSendDialog::OnGraphSelectionChanged(TSharedPtr<FGraphNode> Item, ESelectInfo::Type)
{
	if (bRestoringSelection || !Item.IsValid())
	{
		return;
	}
	SelectedGraph = Item;
	SaveSelection(ActiveProjectId, Item->Id);
}

FReply SOrchestratorSendDialog::OnCancel()
{
	if (TSharedPtr<SWindow> Win = Window.Pin())
	{
		Win->RequestDestroyWindow();
	}
	return FReply::Handled();
}

FReply SOrchestratorSendDialog::OnSend()
{
	const int32 P = ProjectOptions.IndexOfByKey(ProjectCombo->GetSelectedItem());
	if (!Projects.IsValidIndex(P))
	{
		SetStatus(TEXT("Pick a project"));
		return FReply::Handled();
	}
	SendProjectId = Projects[P].Id;
	SendGraphId = SelectedGraph.IsValid() ? SelectedGraph->Id : FString();
	SaveSelection(SendProjectId, SendGraphId);
	GSessionPlace = bPlace;
	GSessionSource = bSourceGeometry;
	NextIndex = 0;
	Sent = 0;
	Errors.Reset();
	bBusy = true;
	SendNext();
	return FReply::Handled();
}

/** One export attempt; false (with a reason) if the exporter is missing or wrote nothing. */
/** glTF exporter options, set explicitly: left to the defaults it exported a Nanite mesh's render
 *  data (the ~3k-triangle fallback of a 14M-triangle body) and baked no Base Color at all
 *  (baseColorFactor 0 = black, only occlusion baked) -- 2026-11-22.
 *  The source model is asked for STATIC meshes only: that is where Nanite hides the real
 *  geometry, while a skeletal mesh's render LOD0 is already full detail and is the data that
 *  carries the skin -- with the source model too, skeletal meshes arrived as static ones. */
static UObject* MakeGltfOptions(UObject* Object, bool bSourceGeometry)
{
	UGLTFExportOptions* Options = NewObject<UGLTFExportOptions>();
	Options->ResetToDefault();
	Options->bExportSourceModel = bSourceGeometry && Object->IsA<UStaticMesh>();
	Options->BakeMaterialInputs = EGLTFMaterialBakeMode::Simple;  // bake complex inputs into textures
	Options->DefaultMaterialBakeSize.X = 2048;
	Options->DefaultMaterialBakeSize.Y = 2048;
	Options->DefaultMaterialBakeSize.bAutoDetect = false;
	// a rig, its clips and shape keys
	Options->bExportVertexSkinWeights = true;
	Options->bExportAnimationSequences = true;
	Options->bExportMorphTargets = true;
	return Options;
}

static bool TryExport(UObject* Object, const FString& Ext, const FString& OutPath, bool bSourceGeometry, FString& OutError)
{
	UExporter* Exporter = UExporter::FindExporter(Object, *Ext);
	if (!Exporter)
	{
		OutError = FString::Printf(TEXT("no .%s exporter for %s"), *Ext, *Object->GetClass()->GetName());
		return false;
	}
	IFileManager::Get().Delete(*OutPath, false, true, true);
	UAssetExportTask* Task = NewObject<UAssetExportTask>();
	Task->AddToRoot();
	Task->Object = Object;
	Task->Exporter = Exporter;
	Task->Filename = OutPath;
	Task->bSelected = false;
	Task->bReplaceIdentical = true;
	Task->bPrompt = false;
	Task->bAutomated = true;
	if (Ext == TEXT("glb"))
	{
		Task->Options = MakeGltfOptions(Object, bSourceGeometry);
	}
	else if (Ext == TEXT("fbx") && Object->IsA<UAnimSequence>())
	{
		// An animation is wanted as just that: skeleton + clip, no preview mesh (the person's
		// call; the orchestrator draws a mesh-less FBX as a stick skeleton that plays the clip).
		UFbxExportOption* Fbx = NewObject<UFbxExportOption>();
		Fbx->bExportPreviewMesh = false;
		Task->Options = Fbx;
	}
	const bool bOk = UExporter::RunAssetExportTask(Task);
	const TArray<FString> TaskErrors = Task->Errors;
	Task->RemoveFromRoot();
	if (!bOk || !FPaths::FileExists(OutPath) || IFileManager::Get().FileSize(*OutPath) <= 0)
	{
		OutError = FString::Printf(TEXT(".%s export failed%s%s"), *Ext,
			TaskErrors.Num() ? TEXT(": ") : TEXT(" (see Output Log)"), TaskErrors.Num() ? *TaskErrors[0] : TEXT(""));
		return false;
	}
	return true;
}

static bool ExtractHairMaterialColors(UMaterialInterface* Mi, FVector3f& OutRootColor, FVector3f& OutTipColor)
{
	if (!Mi)
	{
		return false;
	}
	auto GetVec = [Mi](std::initializer_list<const TCHAR*> Names, FLinearColor& Out) -> bool
	{
		for (const TCHAR* Name : Names)
		{
			if (Mi->GetVectorParameterValue(FMaterialParameterInfo(FName(Name)), Out))
			{
				return true;
			}
		}
		return false;
	};
	auto GetScalar = [Mi](std::initializer_list<const TCHAR*> Names, float& Out) -> bool
	{
		for (const TCHAR* Name : Names)
		{
			if (Mi->GetScalarParameterValue(FMaterialParameterInfo(FName(Name)), Out))
			{
				return true;
			}
		}
		return false;
	};
	auto ToVec3 = [](const FLinearColor& C) -> FVector3f
	{
		return FVector3f(
			FMath::Clamp(C.R, 0.0f, 1.0f),
			FMath::Clamp(C.G, 0.0f, 1.0f),
			FMath::Clamp(C.B, 0.0f, 1.0f));
	};

	FLinearColor RootLin, TipLin;
	if (GetVec({TEXT("RootColor"), TEXT("Root Color")}, RootLin) &&
		GetVec({TEXT("TipColor"), TEXT("Tip Color")}, TipLin))
	{
		OutRootColor = ToVec3(RootLin);
		OutTipColor = ToVec3(TipLin);
		return true;
	}

	float Melanin = 0.0f;
	if (GetScalar({TEXT("Melanin")}, Melanin))
	{
		float Redness = 0.5f;
		GetScalar({TEXT("Redness")}, Redness);
		const float Conc = -FMath::Loge(FMath::Max(1.0f - FMath::Clamp(Melanin, 0.0f, 1.0f), 0.0001f));
		const float Eu = Conc * (1.0f - FMath::Clamp(Redness, 0.0f, 1.0f));
		const float Pheo = Conc * FMath::Clamp(Redness, 0.0f, 1.0f);
		FVector3f Col(
			FMath::Exp(-(Eu * 0.506f + Pheo * 0.343f)),
			FMath::Exp(-(Eu * 0.841f + Pheo * 0.733f)),
			FMath::Exp(-(Eu * 1.653f + Pheo * 1.924f)));
		FLinearColor DyeLin;
		if (GetVec({TEXT("DyeColor"), TEXT("Dye Color")}, DyeLin))
		{
			const FVector3f Dye = ToVec3(DyeLin);
			float DyeMask = 0.0f;
			if (GetScalar({TEXT("DyeMask"), TEXT("DyeIntensity"), TEXT("Dye")}, DyeMask))
			{
				Col = FMath::Lerp(Col, Dye, FMath::Clamp(DyeMask, 0.0f, 1.0f));
			}
			else if (Dye.X < 0.99f || Dye.Y < 0.99f || Dye.Z < 0.99f)
			{
				Col = FVector3f(Col.X * Dye.X, Col.Y * Dye.Y, Col.Z * Dye.Z);
			}
		}
		OutRootColor = OutTipColor = Col;
		return true;
	}

	FLinearColor Direct;
	if (GetVec({TEXT("DyeColor"), TEXT("BaseColor"), TEXT("HairColor"), TEXT("RootColor"), TEXT("DiffuseColor"), TEXT("Color"), TEXT("Albedo")}, Direct))
	{
		const FVector3f Col = ToVec3(Direct);
		if (Col.X > 0.005f || Col.Y > 0.005f || Col.Z > 0.005f)
		{
			OutRootColor = OutTipColor = Col;
			return true;
		}
	}
	return false;
}

template <typename T>
static void AppendPod(TArray<uint8>& Out, const T& Value)
{
	const int32 Offset = Out.AddUninitialized(sizeof(T));
	FMemory::Memcpy(Out.GetData() + Offset, &Value, sizeof(T));
}

/** Extracts lossless source hair strands from UGroomAsset into a compact UGRM v1 binary;
 *  the orchestrator server packs it into a standard Unreal Groom .abc via PyAlembic. */
static bool ExportGroomBinary(UGroomAsset* GroomAsset, const FString& OutPath, FString& OutError)
{
#if !WITH_EDITORONLY_DATA
	OutError = TEXT("groom source data is unavailable without editor-only data");
	return false;
#else
	if (!GroomAsset)
	{
		OutError = TEXT("null groom asset");
		return false;
	}
	const FHairDescription& HairDesc = GroomAsset->GetHairDescription();
	if (!HairDesc.IsValid() || HairDesc.GetNumStrands() <= 0 || HairDesc.GetNumVertices() <= 0)
	{
		OutError = TEXT("groom has no hair description data");
		return false;
	}

	const TVertexAttributesConstRef<FVector3f> VertexPositions =
		HairDesc.VertexAttributes().GetAttributesRef<FVector3f>(HairAttribute::Vertex::Position);
	const TStrandAttributesConstRef<int32> StrandNumVerts =
		HairDesc.StrandAttributes().GetAttributesRef<int32>(HairAttribute::Strand::VertexCount);
	if (!VertexPositions.IsValid() || !StrandNumVerts.IsValid())
	{
		OutError = TEXT("groom hair description is missing positions or vertex counts");
		return false;
	}

	const TStrandAttributesConstRef<int32> StrandGroupIDs =
		HairDesc.StrandAttributes().GetAttributesRef<int32>(HairAttribute::Strand::GroupID);
	const TStrandAttributesConstRef<float> StrandWidths =
		HairDesc.StrandAttributes().GetAttributesRef<float>(HairAttribute::Strand::Width);
	const TStrandAttributesConstRef<FVector2f> StrandRootUVs =
		HairDesc.StrandAttributes().GetAttributesRef<FVector2f>(HairAttribute::Strand::RootUV);
	const TStrandAttributesConstRef<int32> StrandGuides =
		HairDesc.StrandAttributes().GetAttributesRef<int32>(HairAttribute::Strand::Guide);
	const TStrandAttributesConstRef<int32> StrandIDs =
		HairDesc.StrandAttributes().GetAttributesRef<int32>(HairAttribute::Strand::ID);
	const TStrandAttributesConstRef<FVector3f> StrandClosestGuidesF =
		HairDesc.StrandAttributes().GetAttributesRef<FVector3f>(HairAttribute::Strand::ClosestGuides);
	const TStrandAttributesConstRef<FVector3f> StrandGuideWeights =
		HairDesc.StrandAttributes().GetAttributesRef<FVector3f>(HairAttribute::Strand::GuideWeights);
	const TStrandAttributesConstRef<FVector3f> StrandColors =
		HairDesc.StrandAttributes().GetAttributesRef<FVector3f>(HairAttribute::Strand::Color);
	const TStrandAttributesConstRef<float> StrandRoughness =
		HairDesc.StrandAttributes().GetAttributesRef<float>(HairAttribute::Strand::Roughness);

	const TVertexAttributesConstRef<float> VertexWidths =
		HairDesc.VertexAttributes().GetAttributesRef<float>(HairAttribute::Vertex::Width);
	const TVertexAttributesConstRef<FVector3f> VertexColors =
		HairDesc.VertexAttributes().GetAttributesRef<FVector3f>(HairAttribute::Vertex::Color);
	const TVertexAttributesConstRef<float> VertexRoughness =
		HairDesc.VertexAttributes().GetAttributesRef<float>(HairAttribute::Vertex::Roughness);
	const TVertexAttributesConstRef<float> VertexAO =
		HairDesc.VertexAttributes().GetAttributesRef<float>(HairAttribute::Vertex::AO);

	const bool bHasWidth = VertexWidths.IsValid() || StrandWidths.IsValid();
	const bool bHasRootUV = StrandRootUVs.IsValid();
	const bool bHasGuide = StrandGuides.IsValid();
	const bool bHasStrandID = StrandIDs.IsValid();
	const bool bHasClosestGuides = StrandClosestGuidesF.IsValid();
	const bool bHasGuideWeights = StrandGuideWeights.IsValid();
	bool bHasColor = VertexColors.IsValid() || StrandColors.IsValid();
	const bool bHasRoughness = VertexRoughness.IsValid() || StrandRoughness.IsValid();
	const bool bHasAO = VertexAO.IsValid();

	struct FGroupBucket
	{
		int32 GroupID = 0;
		TArray<int32> NumVerts;
		TArray<FVector3f> Positions;
		TArray<float> Widths;
		TArray<FVector2f> RootUVs;
		TArray<int32> Guides;
		TArray<int32> StrandIDs;
		TArray<FIntVector> ClosestGuides;
		TArray<FVector3f> GuideWeights;
		TArray<FVector3f> Colors;
		TArray<float> Roughness;
		TArray<float> AO;
	};

	TMap<int32, int32> GroupIndexByID;
	TArray<FGroupBucket> Buckets;

	const int32 NumStrands = HairDesc.GetNumStrands();
	const int32 NumTotalVerts = HairDesc.GetNumVertices();
	int32 VertexOffset = 0;
	for (int32 s = 0; s < NumStrands; ++s)
	{
		const FStrandID SID(s);
		const int32 Count = StrandNumVerts[SID];
		if (Count < 0 || VertexOffset + Count > NumTotalVerts)
		{
			OutError = TEXT("corrupt hair strand vertex offsets");
			return false;
		}
		if (Count < 2)
		{
			VertexOffset += Count;
			continue;
		}
		const int32 GroupID = StrandGroupIDs.IsValid() ? StrandGroupIDs[SID] : 0;
		int32* BucketIdx = GroupIndexByID.Find(GroupID);
		if (!BucketIdx)
		{
			const int32 NewIdx = Buckets.AddDefaulted();
			Buckets[NewIdx].GroupID = GroupID;
			BucketIdx = &GroupIndexByID.Add(GroupID, NewIdx);
		}
		FGroupBucket& B = Buckets[*BucketIdx];
		B.NumVerts.Add(Count);
		if (bHasRootUV) { B.RootUVs.Add(StrandRootUVs[SID]); }
		if (bHasGuide) { B.Guides.Add(StrandGuides[SID]); }
		if (bHasStrandID) { B.StrandIDs.Add(StrandIDs[SID]); }
		if (bHasClosestGuides)
		{
			const FVector3f CG = StrandClosestGuidesF[SID];
			B.ClosestGuides.Add(FIntVector(FMath::RoundToInt(CG.X), FMath::RoundToInt(CG.Y), FMath::RoundToInt(CG.Z)));
		}
		if (bHasGuideWeights) { B.GuideWeights.Add(StrandGuideWeights[SID]); }

		for (int32 v = 0; v < Count; ++v)
		{
			const FVertexID VID(VertexOffset + v);
			B.Positions.Add(VertexPositions[VID]);
			if (bHasWidth) { B.Widths.Add(VertexWidths.IsValid() ? VertexWidths[VID] : StrandWidths[SID]); }
			if (bHasColor) { B.Colors.Add(VertexColors.IsValid() ? VertexColors[VID] : StrandColors[SID]); }
			if (bHasRoughness) { B.Roughness.Add(VertexRoughness.IsValid() ? VertexRoughness[VID] : StrandRoughness[SID]); }
			if (bHasAO) { B.AO.Add(VertexAO[VID]); }
		}
		VertexOffset += Count;
	}

	if (Buckets.Num() == 0)
	{
		OutError = TEXT("groom has no strands with >= 2 vertices");
		return false;
	}

	auto ResolveGroupMaterial = [GroomAsset](int32 BucketIdx) -> UMaterialInterface*
	{
		const TArray<FHairGroupsMaterial>& Mats = GroomAsset->GetHairGroupsMaterials();
		const TArray<FHairGroupsRendering>& Rend = GroomAsset->GetHairGroupsRendering();
		if (Rend.IsValidIndex(BucketIdx))
		{
			const FName Slot = Rend[BucketIdx].MaterialSlotName;
			for (const FHairGroupsMaterial& GM : Mats)
			{
				if (GM.SlotName == Slot && GM.Material)
				{
					return GM.Material.Get();
				}
			}
		}
		if (Mats.IsValidIndex(BucketIdx) && Mats[BucketIdx].Material)
		{
			return Mats[BucketIdx].Material.Get();
		}
		return (Mats.Num() > 0 && Mats[0].Material) ? Mats[0].Material.Get() : nullptr;
	};

	if (!bHasColor)
	{
		TArray<TPair<FVector3f, FVector3f>> BucketColors;
		BucketColors.Reserve(Buckets.Num());
		bool bAnyMatColor = false;
		for (int32 i = 0; i < Buckets.Num(); ++i)
		{
			FVector3f RootCol(0.45f, 0.35f, 0.25f);
			FVector3f TipCol = RootCol;
			if (ExtractHairMaterialColors(ResolveGroupMaterial(i), RootCol, TipCol))
			{
				bAnyMatColor = true;
			}
			BucketColors.Add({RootCol, TipCol});
		}
		if (bAnyMatColor)
		{
			bHasColor = true;
			for (int32 i = 0; i < Buckets.Num(); ++i)
			{
				FGroupBucket& B = Buckets[i];
				const FVector3f RootCol = BucketColors[i].Key;
				const FVector3f TipCol = BucketColors[i].Value;
				B.Colors.Reserve(B.Positions.Num());
				for (const int32 Count : B.NumVerts)
				{
					for (int32 v = 0; v < Count; ++v)
					{
						const float T = Count > 1 ? static_cast<float>(v) / static_cast<float>(Count - 1) : 0.0f;
						B.Colors.Add(FMath::Lerp(RootCol, TipCol, T));
					}
				}
			}
		}
	}

	const TArray<FHairGroupInfoWithVisibility>& GroupsInfo = GroomAsset->GetHairGroupsInfo();
	auto ResolveGroupName = [&GroupsInfo, GroomAsset](int32 GroupID, int32 FallbackIdx) -> FString
	{
		for (const FHairGroupInfoWithVisibility& Info : GroupsInfo)
		{
			if (Info.GroupID == GroupID && !Info.GroupName.IsNone())
			{
				return Info.GroupName.ToString();
			}
		}
		if (GroupsInfo.IsValidIndex(FallbackIdx) && !GroupsInfo[FallbackIdx].GroupName.IsNone())
		{
			return GroupsInfo[FallbackIdx].GroupName.ToString();
		}
		return FString::Printf(TEXT("%s_%d"), *GroomAsset->GetName(), GroupID);
	};

	uint32 Flags = 0;
	if (bHasWidth) { Flags |= 1u << 0; }
	if (bHasRootUV) { Flags |= 1u << 1; }
	if (bHasGuide) { Flags |= 1u << 2; }
	if (bHasStrandID) { Flags |= 1u << 3; }
	if (bHasClosestGuides) { Flags |= 1u << 4; }
	if (bHasGuideWeights) { Flags |= 1u << 5; }
	if (bHasColor) { Flags |= 1u << 6; }
	if (bHasRoughness) { Flags |= 1u << 7; }
	if (bHasAO) { Flags |= 1u << 8; }

	TArray<uint8> Binary;
	Binary.Reserve(1024 * 64);
	Binary.Append(reinterpret_cast<const uint8*>("UGRM"), 4);
	AppendPod<uint32>(Binary, 1u);
	AppendPod<uint32>(Binary, static_cast<uint32>(Buckets.Num()));

	for (int32 i = 0; i < Buckets.Num(); ++i)
	{
		const FGroupBucket& B = Buckets[i];
		const FString Name = ResolveGroupName(B.GroupID, i);
		FTCHARToUTF8 NameUtf8(*Name);
		const uint32 NameLen = static_cast<uint32>(NameUtf8.Length());
		AppendPod<uint32>(Binary, NameLen);
		if (NameLen > 0)
		{
			Binary.Append(reinterpret_cast<const uint8*>(NameUtf8.Get()), NameLen);
		}
		AppendPod<int32>(Binary, B.GroupID);
		AppendPod<uint32>(Binary, static_cast<uint32>(B.NumVerts.Num()));
		AppendPod<uint32>(Binary, static_cast<uint32>(B.Positions.Num()));
		AppendPod<uint32>(Binary, Flags);

		auto AppendArray = [&Binary](const auto& Arr)
		{
			if (Arr.Num() > 0)
			{
				Binary.Append(reinterpret_cast<const uint8*>(Arr.GetData()), Arr.Num() * sizeof(Arr[0]));
			}
		};
		AppendArray(B.NumVerts);
		AppendArray(B.Positions);
		if (bHasWidth) { AppendArray(B.Widths); }
		if (bHasRootUV) { AppendArray(B.RootUVs); }
		if (bHasGuide) { AppendArray(B.Guides); }
		if (bHasStrandID) { AppendArray(B.StrandIDs); }
		if (bHasClosestGuides) { AppendArray(B.ClosestGuides); }
		if (bHasGuideWeights) { AppendArray(B.GuideWeights); }
		if (bHasColor) { AppendArray(B.Colors); }
		if (bHasRoughness) { AppendArray(B.Roughness); }
		if (bHasAO) { AppendArray(B.AO); }
	}

	if (!FFileHelper::SaveArrayToFile(Binary, *OutPath))
	{
		OutError = TEXT("couldn't write temporary groom file");
		return false;
	}
	return true;
#endif
}

bool SOrchestratorSendDialog::ExportOne(UObject* Object, FString& OutPath, FString& OutMime, FString& OutError) const
{
	// Meshes: GLB first -- the orchestrator shows it natively and the glTF exporter carries baked
	// materials -- and FBX when the GLB fails. Animations: FBX, skeleton + clip only.
	TArray<TPair<FString, FString>> Formats;
	if (Object->IsA<UTexture>())
	{
		Formats.Add({TEXT("png"), TEXT("image/png")});
	}
	else if (Object->IsA<UAnimSequence>())
	{
		Formats.Add({TEXT("fbx"), TEXT("model/fbx")});
	}
	else if (UGroomAsset* Groom = Cast<UGroomAsset>(Object))
	{
		const FString Dir = FPaths::ConvertRelativePathToFull(FPaths::ProjectSavedDir() / TEXT("Orchestrator") / TEXT("Outgoing"));
		IFileManager::Get().MakeDirectory(*Dir, true);
		OutPath = Dir / (OrchestratorUtils::SafeName(Object->GetName(), TEXT("Groom")) + TEXT(".uegroom"));
		if (ExportGroomBinary(Groom, OutPath, OutError))
		{
			OutMime = TEXT("application/x-ue-groom");
			return true;
		}
		OutError = Object->GetName() + TEXT(": ") + OutError;
		return false;
	}
	else if (Object->IsA<UStaticMesh>() || Object->IsA<USkeletalMesh>())
	{
		Formats.Add({TEXT("glb"), TEXT("model/gltf-binary")});
		Formats.Add({TEXT("fbx"), TEXT("model/fbx")});
	}
	else
	{
		OutError = FString::Printf(TEXT("%s: a %s can't be sent (meshes, grooms, animations and textures can)"),
			*Object->GetName(), *Object->GetClass()->GetName());
		return false;
	}
	// Exporters (the FBX SDK above all) don't create the folder they write into.
	const FString Dir = FPaths::ConvertRelativePathToFull(FPaths::ProjectSavedDir() / TEXT("Orchestrator") / TEXT("Outgoing"));
	IFileManager::Get().MakeDirectory(*Dir, true);

	TArray<FString> Tried;
	for (const TPair<FString, FString>& Format : Formats)
	{
		OutPath = Dir / (OrchestratorUtils::SafeName(Object->GetName(), TEXT("Asset")) + TEXT(".") + Format.Key);
		FString Why;
		if (TryExport(Object, Format.Key, OutPath, bSourceGeometry, Why))
		{
			OutMime = Format.Value;
			return true;
		}
		Tried.Add(Why);
	}
	OutError = Object->GetName() + TEXT(": ") + FString::Join(Tried, TEXT("; "));
	return false;
}

static TArray<UMaterialInterface*> MeshMaterials(UObject* Object)
{
	TArray<UMaterialInterface*> Mats;
	if (const UStaticMesh* SM = Cast<UStaticMesh>(Object))
	{
		for (const FStaticMaterial& M : SM->GetStaticMaterials())
		{
			Mats.Add(M.MaterialInterface);
		}
	}
	else if (const USkeletalMesh* SK = Cast<USkeletalMesh>(Object))
	{
		for (const FSkeletalMaterial& M : SK->GetMaterials())
		{
			Mats.Add(M.MaterialInterface);
		}
	}
	else if (const UGroomAsset* Groom = Cast<UGroomAsset>(Object))
	{
		for (const FHairGroupsMaterial& M : Groom->GetHairGroupsMaterials())
		{
			Mats.Add(M.Material.Get());
		}
	}
	return Mats;
}

/** Unreal's glTF exporter can't read a Substrate material graph: a mesh on the Interchange
 *  glTF material (M_GLTF, r.Substrate=1) came out black (Base Color 0), though its instance
 *  holds plain glTF-named texture parameters. Those textures go along as PNG parts
 *  (tex_N) with a map of which material slot each fills; the server writes them into the
 *  GLB's materials (core/glb_patch.py), only where the exporter left the slot empty. */
static FString CollectMaterialTextures(UObject* Object, TArray<OrchestratorUtils::FMultipartFile>& Files)
{
	// glTF slot -> the texture parameter names that may fill it, first match wins
	struct FSlot
	{
		const TCHAR* Slot;
		const TCHAR* Params[5];
	};
	static const FSlot Slots[] = {
		{TEXT("baseColor"), {TEXT("BaseColorTexture"), TEXT("BaseColor"), TEXT("Albedo"), TEXT("DiffuseTexture"), TEXT("Diffuse")}},
		{TEXT("metallicRoughness"), {TEXT("MetallicRoughnessTexture"), nullptr, nullptr, nullptr, nullptr}},
		{TEXT("normal"), {TEXT("NormalTexture"), TEXT("Normal"), nullptr, nullptr, nullptr}},
		{TEXT("emissive"), {TEXT("EmissiveTexture"), nullptr, nullptr, nullptr, nullptr}},
	};
	const FString Dir = FPaths::ConvertRelativePathToFull(FPaths::ProjectSavedDir() / TEXT("Orchestrator") / TEXT("Outgoing"));
	IFileManager::Get().MakeDirectory(*Dir, true);
	TSharedRef<FJsonObject> Fixups = MakeShared<FJsonObject>();
	TMap<FString, FString> KeyOfTexture;  // one texture used by several materials goes once
	for (UMaterialInterface* Mi : MeshMaterials(Object))
	{
		if (!Mi)
		{
			continue;
		}
		TSharedRef<FJsonObject> Fix = MakeShared<FJsonObject>();
		for (const FSlot& Slot : Slots)
		{
			for (const TCHAR* ParamName : Slot.Params)
			{
				if (!ParamName)
				{
					break;
				}
				UTexture* Tex = nullptr;
				if (!Mi->GetTextureParameterValue(FMaterialParameterInfo(FName(ParamName)), Tex) || !Tex)
				{
					continue;
				}
				const FString TexPath = Tex->GetPathName();
				// the Interchange material's 1x1 white/flat placeholders mean "not set"
				if (TexPath.StartsWith(TEXT("/InterchangeAssets/")) || TexPath.StartsWith(TEXT("/Engine/")))
				{
					continue;
				}
				FString* Key = KeyOfTexture.Find(TexPath);
				if (!Key)
				{
					const FString NewKey = FString::Printf(TEXT("tex_%d"), KeyOfTexture.Num());
					const FString PngPath = Dir / (OrchestratorUtils::SafeName(Tex->GetName(), NewKey) + TEXT(".png"));
					FString Why;
					if (!TryExport(Tex, TEXT("png"), PngPath, false, Why))
					{
						UE_LOG(LogTemp, Warning, TEXT("[Orchestrator] %s: %s"), *TexPath, *Why);
						break;
					}
					OrchestratorUtils::FMultipartFile File;
					File.Field = NewKey;
					File.FileName = FPaths::GetCleanFilename(PngPath);
					File.Mime = TEXT("image/png");
					FFileHelper::LoadFileToArray(File.Data, *PngPath);
					IFileManager::Get().Delete(*PngPath, false, true, true);
					Files.Add(MoveTemp(File));
					Key = &KeyOfTexture.Add(TexPath, NewKey);
				}
				Fix->SetStringField(Slot.Slot, *Key);
				break;
			}
		}
		FLinearColor Factor;
		if (Mi->GetVectorParameterValue(FMaterialParameterInfo(TEXT("BaseColorFactor")), Factor))
		{
			TArray<TSharedPtr<FJsonValue>> Rgba;
			for (float V : {Factor.R, Factor.G, Factor.B, Factor.A})
			{
				Rgba.Add(MakeShared<FJsonValueNumber>(V));
			}
			Fix->SetArrayField(TEXT("baseColorFactor"), Rgba);
		}
		if (Fix->Values.Num() > 0)
		{
			Fixups->SetObjectField(Mi->GetName(), Fix);
		}
	}
	return Fixups->Values.Num() > 0 ? OrchestratorUtils::ToJson(Fixups) : FString();
}

/** What the orchestrator needs to tell why a mesh's colour didn't survive the glTF export,
 *  sent with the upload (meta.bridge_diag) and logged: per material its chain, shading model,
 *  Material Attributes / Substrate wiring, and the texture + colour parameters it sets. */
static FString DescribeMaterials(UObject* Object)
{
	const TArray<UMaterialInterface*> Mats = MeshMaterials(Object);
	if (Mats.Num() == 0)
	{
		return FString();
	}
	FString Out;
	const IConsoleVariable* SubstrateVar = IConsoleManager::Get().FindConsoleVariable(TEXT("r.Substrate"));
	Out += FString::Printf(TEXT("UE %s, r.Substrate=%d\n"), *FEngineVersion::Current().ToString(),
		SubstrateVar ? SubstrateVar->GetInt() : -1);
	for (UMaterialInterface* Mi : Mats)
	{
		if (!Mi)
		{
			Out += TEXT("- (empty slot)\n");
			continue;
		}
		FString Chain = Mi->GetPathName();
		for (const UMaterialInstance* Inst = Cast<UMaterialInstance>(Mi); Inst && Inst->Parent; Inst = Cast<UMaterialInstance>(Inst->Parent))
		{
			Chain += TEXT(" <- ") + Inst->Parent->GetPathName();
		}
		Out += TEXT("- ") + Chain + TEXT("\n");
		if (const UMaterial* Base = Mi->GetMaterial())
		{
			const FMaterialShadingModelField Models = Base->GetShadingModels();
			const UEnum* ModelEnum = StaticEnum<EMaterialShadingModel>();
			FString ModelNames;
			for (int32 i = 0; i < (int32)MSM_NUM; ++i)
			{
				if (Models.HasShadingModel((EMaterialShadingModel)i))
				{
					ModelNames += (ModelNames.IsEmpty() ? TEXT("") : TEXT(",")) + ModelEnum->GetNameStringByValue(i);
				}
			}
			const UMaterialEditorOnlyData* Ed = Base->GetEditorOnlyData();
			Out += FString::Printf(TEXT("  shading=%s materialAttributes=%d baseColorLinked=%d frontMaterialLinked=%d domain=%d blend=%d\n"),
				*ModelNames, Base->bUseMaterialAttributes ? 1 : 0,
				Ed && Ed->BaseColor.IsConnected() ? 1 : 0,
				Ed && Ed->FrontMaterial.IsConnected() ? 1 : 0,
				(int32)Base->MaterialDomain, (int32)Base->BlendMode);
		}
		TArray<FMaterialParameterInfo> Infos;
		TArray<FGuid> Ids;
		Mi->GetAllTextureParameterInfo(Infos, Ids);
		for (const FMaterialParameterInfo& Info : Infos)
		{
			UTexture* Tex = nullptr;
			if (Mi->GetTextureParameterValue(Info, Tex) && Tex)
			{
				Out += FString::Printf(TEXT("  tex %s = %s (sRGB=%d)\n"), *Info.Name.ToString(), *Tex->GetPathName(), Tex->SRGB ? 1 : 0);
			}
		}
		Infos.Reset();
		Ids.Reset();
		Mi->GetAllVectorParameterInfo(Infos, Ids);
		for (const FMaterialParameterInfo& Info : Infos)
		{
			FLinearColor C;
			if (Mi->GetVectorParameterValue(Info, C))
			{
				Out += FString::Printf(TEXT("  vec %s = (%.3f, %.3f, %.3f, %.3f)\n"), *Info.Name.ToString(), C.R, C.G, C.B, C.A);
			}
		}
		Infos.Reset();
		Ids.Reset();
		Mi->GetAllScalarParameterInfo(Infos, Ids);
		for (const FMaterialParameterInfo& Info : Infos)
		{
			float S = 0.0f;
			if (Mi->GetScalarParameterValue(Info, S))
			{
				Out += FString::Printf(TEXT("  sca %s = %.4f\n"), *Info.Name.ToString(), S);
			}
		}
	}
	return Out.Left(20000);
}

void SOrchestratorSendDialog::SendNext()
{
	if (NextIndex >= Assets.Num())
	{
		bBusy = false;
		FString Done = FString::Printf(TEXT("Sent %d of %d"), Sent, Assets.Num());
		if (Errors.Num())
		{
			Done += TEXT("\n") + FString::Join(Errors, TEXT("\n"));
		}
		SetStatus(Done);
		FOrchestratorConnection::Notify(TEXT("Orchestrator: ") + Done.Replace(TEXT("\n"), TEXT("; ")), Errors.Num() > 0);
		if (Errors.Num() == 0)
		{
			OnCancel();
		}
		return;
	}
	const FAssetData Data = Assets[NextIndex++];
	SetStatus(FString::Printf(TEXT("Sending %s (%d/%d)..."), *Data.AssetName.ToString(), NextIndex, Assets.Num()));

	UObject* Object = Data.GetAsset();
	FString Path, Mime, Error;
	if (!Object || !ExportOne(Object, Path, Mime, Error))
	{
		Errors.Add(Object ? Error : Data.AssetName.ToString() + TEXT(": couldn't load"));
		SendNext();
		return;
	}
	TArray<uint8> FileData;
	FFileHelper::LoadFileToArray(FileData, *Path);
	IFileManager::Get().Delete(*Path, false, true, true);

	TMap<FString, FString> Fields;
	Fields.Add(TEXT("project_id"), SendProjectId);
	Fields.Add(TEXT("dashboard_id"), SendGraphId);
	Fields.Add(TEXT("place"), bPlace ? TEXT("true") : TEXT("false"));
	Fields.Add(TEXT("source_path"), Data.GetObjectPathString());
	if (Mime == TEXT("application/x-ue-groom"))
	{
		Fields.Add(TEXT("groom"), TEXT("true"));
	}
	const FString Diag = DescribeMaterials(Object);
	if (!Diag.IsEmpty())
	{
		UE_LOG(LogTemp, Log, TEXT("[Orchestrator] materials of %s:\n%s"), *Data.AssetName.ToString(), *Diag);
		Fields.Add(TEXT("diagnostics"), Diag);
	}
	TArray<OrchestratorUtils::FMultipartFile> Files;
	Files.Add({TEXT("file"), FPaths::GetCleanFilename(Path), Mime, MoveTemp(FileData)});
	if (Mime == TEXT("model/gltf-binary"))
	{
		const FString Fixups = CollectMaterialTextures(Object, Files);
		if (!Fixups.IsEmpty())
		{
			Fields.Add(TEXT("material_fixups"), Fixups);
		}
	}
	TArray<uint8> Body;
	const FString ContentType = OrchestratorUtils::BuildMultipartFiles(Fields, Files, Body);

	TSharedRef<IHttpRequest, ESPMode::ThreadSafe> Req = Connection->NewRequest(TEXT("POST"), TEXT("/api/bridge/device/upload"));
	Req->SetHeader(TEXT("Content-Type"), ContentType);
	Req->SetContent(MoveTemp(Body));
	Req->SetTimeout(900.f);
	TWeakPtr<SOrchestratorSendDialog> Weak = StaticCastSharedRef<SOrchestratorSendDialog>(AsShared());
	const FString Name = Data.AssetName.ToString();
	Req->OnProcessRequestComplete().BindLambda([Weak, Name](FHttpRequestPtr, FHttpResponsePtr Resp, bool bOk)
	{
		TSharedPtr<SOrchestratorSendDialog> Self = Weak.Pin();
		if (!Self.IsValid())
		{
			return;
		}
		if (bOk && Resp.IsValid() && Resp->GetResponseCode() == 201)
		{
			Self->Sent++;
		}
		else
		{
			FString Detail = Resp.IsValid() ? Resp->GetContentAsString().Left(300) : TEXT("no answer");
			Self->Errors.Add(FString::Printf(TEXT("%s: upload failed (%d) %s"), *Name, Resp.IsValid() ? Resp->GetResponseCode() : 0, *Detail));
		}
		Self->SendNext();
	});
	Req->ProcessRequest();
}

#undef LOCTEXT_NAMESPACE

#include "OrchestratorView.h"

#include "Components/MeshComponent.h"
#include "Components/SkeletalMeshComponent.h"
#include "Components/StaticMeshComponent.h"
#include "ContentBrowserModule.h"
#include "Dom/JsonObject.h"
#include "Dom/JsonValue.h"
#include "Editor.h"
#include "Engine/Selection.h"
#include "Engine/SkeletalMesh.h"
#include "Engine/StaticMesh.h"
#include "Engine/World.h"
#include "Framework/Application/SlateApplication.h"
#include "GameFramework/Actor.h"
#include "IContentBrowserSingleton.h"
#include "ImageUtils.h"
#include "LevelEditorViewport.h"
#include "Materials/MaterialInterface.h"
#include "Modules/ModuleManager.h"
#include "UnrealClient.h"
#include "Widgets/SWindow.h"

namespace OrchestratorView
{
	// A phone doesn't need more, and the server takes 16 MB per message.
	static constexpr int32 MaxSide = 2560;
	static constexpr int32 MaxItems = 30;

	static TArray<TSharedRef<SWindow>> Windows()
	{
		TArray<TSharedRef<SWindow>> Found;
		for (const TSharedRef<SWindow>& Window : FSlateApplication::Get().GetTopLevelWindows())
		{
			if (Window->IsVisible() && !Window->IsWindowMinimized() && !Window->GetTitle().IsEmpty())
			{
				Found.Add(Window);
			}
		}
		return Found;
	}

	TArray<FString> WindowTitles()
	{
		TArray<FString> Titles;
		for (const TSharedRef<SWindow>& Window : Windows())
		{
			Titles.AddUnique(Window->GetTitle().ToString());
		}
		return Titles;
	}

	static FLevelEditorViewportClient* LevelView()
	{
		if (GCurrentLevelEditingViewportClient)
		{
			return GCurrentLevelEditingViewportClient;
		}
		return GEditor && GEditor->GetLevelViewportClients().Num() ? GEditor->GetLevelViewportClients()[0] : nullptr;
	}

	static bool Encode(TArray<FColor>& Pixels, int32 Width, int32 Height, TArray64<uint8>& OutPng, FString& OutError)
	{
		if (Width <= 0 || Height <= 0 || Pixels.Num() < Width * Height)
		{
			OutError = TEXT("Unreal gave an empty picture");
			return false;
		}
		for (FColor& Pixel : Pixels)
		{
			Pixel.A = 255;
		}
		const float Scale = float(MaxSide) / FMath::Max(Width, Height);
		if (Scale < 1.f)
		{
			const int32 SmallWidth = FMath::Max(1, FMath::RoundToInt(Width * Scale));
			const int32 SmallHeight = FMath::Max(1, FMath::RoundToInt(Height * Scale));
			TArray<FColor> Small;
			FImageUtils::ImageResize(Width, Height, Pixels, SmallWidth, SmallHeight, Small, /*bLinearSpace=*/false);
			Pixels = MoveTemp(Small);
			Width = SmallWidth;
			Height = SmallHeight;
		}
		FImageUtils::PNGCompressImageArray(Width, Height, TArrayView64<const FColor>(Pixels.GetData(), Pixels.Num()), OutPng);
		return OutPng.Num() > 0;
	}

	bool Capture(const FString& WindowTitle, TArray64<uint8>& OutPng, FString& OutError)
	{
		TArray<FColor> Pixels;
		if (!WindowTitle.IsEmpty())
		{
			for (const TSharedRef<SWindow>& Window : Windows())
			{
				if (Window->GetTitle().ToString() == WindowTitle)
				{
					FIntVector Size;
					if (!FSlateApplication::Get().TakeScreenshot(Window, Pixels, Size))
					{
						OutError = TEXT("Unreal could not draw that window");
						return false;
					}
					return Encode(Pixels, Size.X, Size.Y, OutPng, OutError);
				}
			}
			OutError = TEXT("that window is not open any more");
			return false;
		}

		FLevelEditorViewportClient* View = LevelView();
		FViewport* Viewport = View ? View->Viewport : nullptr;
		if (!Viewport || Viewport->GetSizeXY().X <= 0)
		{
			OutError = TEXT("no level viewport is open");
			return false;
		}
		// Nothing redraws by itself while the editor is in the background.
		Viewport->Draw(/*bShouldPresent=*/false);
		if (!GetViewportScreenShot(Viewport, Pixels))
		{
			OutError = TEXT("Unreal could not read the viewport");
			return false;
		}
		return Encode(Pixels, Viewport->GetSizeXY().X, Viewport->GetSizeXY().Y, OutPng, OutError);
	}

	static TArray<TSharedPtr<FJsonValue>> Numbers(double A, double B, double C)
	{
		return {MakeShared<FJsonValueNumber>(A), MakeShared<FJsonValueNumber>(B), MakeShared<FJsonValueNumber>(C)};
	}

	static TSharedRef<FJsonObject> DescribeActor(const AActor* Actor)
	{
		TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
		Out->SetStringField(TEXT("label"), Actor->GetActorLabel());
		Out->SetStringField(TEXT("path"), Actor->GetPathName());
		Out->SetStringField(TEXT("class"), Actor->GetClass()->GetPathName());
		const FVector Location = Actor->GetActorLocation();
		const FRotator Rotation = Actor->GetActorRotation();
		const FVector Scale = Actor->GetActorScale3D();
		Out->SetArrayField(TEXT("location"), Numbers(Location.X, Location.Y, Location.Z));
		Out->SetArrayField(TEXT("rotation_pitch_yaw_roll"), Numbers(Rotation.Pitch, Rotation.Yaw, Rotation.Roll));
		Out->SetArrayField(TEXT("scale"), Numbers(Scale.X, Scale.Y, Scale.Z));

		TArray<TSharedPtr<FJsonValue>> Meshes;
		TInlineComponentArray<UMeshComponent*> Components(Actor);
		for (const UMeshComponent* Component : Components)
		{
			if (Meshes.Num() >= MaxItems)
			{
				break;
			}
			const UObject* Mesh = nullptr;
			if (const UStaticMeshComponent* Static = Cast<UStaticMeshComponent>(Component))
			{
				Mesh = Static->GetStaticMesh();
			}
			else if (const USkeletalMeshComponent* Skeletal = Cast<USkeletalMeshComponent>(Component))
			{
				Mesh = Skeletal->GetSkeletalMeshAsset();
			}
			TSharedRef<FJsonObject> Item = MakeShared<FJsonObject>();
			Item->SetStringField(TEXT("component"), Component->GetName());
			Item->SetStringField(TEXT("mesh"), Mesh ? Mesh->GetPathName() : FString());
			TArray<TSharedPtr<FJsonValue>> Materials;
			for (int32 Index = 0; Index < FMath::Min(Component->GetNumMaterials(), MaxItems); ++Index)
			{
				const UMaterialInterface* Material = Component->GetMaterial(Index);
				Materials.Add(MakeShared<FJsonValueString>(Material ? Material->GetPathName() : FString()));
			}
			Item->SetArrayField(TEXT("materials"), Materials);
			Meshes.Add(MakeShared<FJsonValueObject>(Item));
		}
		Out->SetArrayField(TEXT("meshes"), Meshes);
		return Out;
	}

	TSharedRef<FJsonObject> DescribeSelection()
	{
		TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
		Out->SetStringField(TEXT("app"), TEXT("unreal"));
		if (!GEditor)
		{
			return Out;
		}
		if (const UWorld* World = GEditor->GetEditorWorldContext().World())
		{
			Out->SetStringField(TEXT("level"), World->GetPathName());
		}
		if (const FLevelEditorViewportClient* View = LevelView())
		{
			const FVector Location = View->GetViewLocation();
			const FRotator Rotation = View->GetViewRotation();
			TSharedRef<FJsonObject> Camera = MakeShared<FJsonObject>();
			Camera->SetArrayField(TEXT("location"), Numbers(Location.X, Location.Y, Location.Z));
			Camera->SetArrayField(TEXT("rotation_pitch_yaw_roll"), Numbers(Rotation.Pitch, Rotation.Yaw, Rotation.Roll));
			Camera->SetNumberField(TEXT("fov"), View->ViewFOV);
			Out->SetObjectField(TEXT("camera"), Camera);
		}

		USelection* Selected = GEditor->GetSelectedActors();
		TArray<TSharedPtr<FJsonValue>> Actors;
		for (FSelectionIterator It(*Selected); It && Actors.Num() < MaxItems; ++It)
		{
			if (const AActor* Actor = Cast<AActor>(*It))
			{
				Actors.Add(MakeShared<FJsonValueObject>(DescribeActor(Actor)));
			}
		}
		Out->SetNumberField(TEXT("selected_actor_count"), Selected->Num());
		Out->SetArrayField(TEXT("selected_actors"), Actors);

		TArray<FAssetData> Assets;
		FModuleManager::LoadModuleChecked<FContentBrowserModule>(TEXT("ContentBrowser")).Get().GetSelectedAssets(Assets);
		TArray<TSharedPtr<FJsonValue>> AssetPaths;
		for (int32 Index = 0; Index < FMath::Min(Assets.Num(), MaxItems); ++Index)
		{
			AssetPaths.Add(MakeShared<FJsonValueString>(Assets[Index].GetObjectPathString()));
		}
		Out->SetArrayField(TEXT("selected_in_content_browser"), AssetPaths);
		return Out;
	}
}

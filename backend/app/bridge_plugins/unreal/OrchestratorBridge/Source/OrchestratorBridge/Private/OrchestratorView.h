#pragma once

#include "CoreMinimal.h"

class FJsonObject;

/**
 * "Show Unreal" on the orchestrator's page: pictures of the level viewport or of
 * any open editor window (Blueprint, Content Browser...), and what is selected,
 * so an agent can be told what to fix from a phone. Stills only -- a live
 * picture of the editor is Epic's own Pixel Streaming, not ours.
 * The page's half: frontend/src/components/LiveView.tsx.
 *
 * Game thread only.
 */
namespace OrchestratorView
{
	/** Titles of the visible editor windows. */
	TArray<FString> WindowTitles();

	/** PNG of the window with this title, or of the level viewport for an empty one. */
	bool Capture(const FString& WindowTitle, TArray64<uint8>& OutPng, FString& OutError);

	/** Level, camera, selected actors and selected assets. */
	TSharedRef<FJsonObject> DescribeSelection();
}

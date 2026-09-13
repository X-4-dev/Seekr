<#
    Deviation 3: a transfer without SupportsClaims runs unclaimed. That is right for the
    retry source and for test fakes, and a silent disaster for a REAL seam -- a production
    transfer that lost these methods would gather without claiming and duplicate everything.
#>

BeforeAll { Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force }

Describe 'Both real transfer seams implement every claim method' {
    BeforeAll {
        $script:names = @('SupportsClaims', 'ClaimAlbums', 'SlotStates', 'CommitAlbums', 'ReleaseAlbums',
                          'FailAlbums', 'ListClaims', 'ReapBatch', 'ReconcileOwn', 'ExpireFailed',
                          'ExpireOwner', 'TouchClaim', 'EndTouch', 'CleanClaimBatch')
    }

    It 'the Local seam' {
        $t = InModuleScope PnPipeline { New-PnLocalTransfer -Config @{ LocalCompletedRoot = 'C:\nowhere' } }
        foreach ($n in $script:names) { $t.PSObject.Methods[$n] | Should -Not -BeNullOrEmpty -Because $n }
    }

    It 'the WinSCP seam' {
        $t = InModuleScope PnPipeline {
            New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                CompletedPath = '/completed'; MusicDownloadPath = '/music_download' }
        }
        foreach ($n in $script:names) { $t.PSObject.Methods[$n] | Should -Not -BeNullOrEmpty -Because $n }
    }

    It 'the retry source does NOT claim' {
        $t = InModuleScope PnPipeline { New-PnRetryTransfer -Config @{ FailedDir = 'C:\nowhere'; StateDir = 'C:\nowhere' } }
        $t.PSObject.Methods['SupportsClaims'] | Should -BeNullOrEmpty
    }
}

class Cloudalbumsync < Formula
  include Language::Python::Virtualenv

  desc "Sync a macOS Photos library to a NAS and Immich"
  homepage "https://cloudalbumsync.combsmith.com"
  url "https://files.pythonhosted.org/packages/6b/61/b2a7ddfc66f407bc0803b2a7148beecf8fb0244f4e701d8343d37fca0b7c/cloudalbumsync-0.1.0.tar.gz"
  sha256 "ef72daeb0b1bdaea21189baa9ad5cb2c6e8415ebfa6f1d78b9aa8010783ec1be"
  license "MIT"

  depends_on "libyaml"
  depends_on :macos
  depends_on "python@3.13"

  resource "anyio" do
    url "https://files.pythonhosted.org/packages/a1/98/7e457a3b014976887a050561955c0b76e1e7e2d6e27b78ecef2ef80518f2/anyio-4.16.0.tar.gz"
    sha256 "59bb03251907983d1603d27c3087ddb1e93299ea2163adcdba37899a4fb12ffb"
  end

  resource "certifi" do
    url "https://files.pythonhosted.org/packages/51/33/4cd27639502f010084bcef7a2036391dd637439901341ce1a530f36f6e51/certifi-2026.11.20.tar.gz"
    sha256 "af1cb240a8133f105aa52684a3a3258339d7f2fd0bd4e2812698ff5cf5588c4e"
  end

  resource "h11" do
    url "https://files.pythonhosted.org/packages/01/ee/02a2c011bdab74c6fb3c75474d40b3052059d95df7e73351460c8588d963/h11-0.16.0.tar.gz"
    sha256 "4e35b956cf45792e4caa5885e69fba00bdbc6ffafbfa020300e549b208ee5ff1"
  end

  resource "httpcore" do
    url "https://files.pythonhosted.org/packages/06/94/82699a10bca87a5556c9c59b5963f2d039dbd239f25bc2a63907a05a14cb/httpcore-1.0.9.tar.gz"
    sha256 "6e34463af53fd2ab5d807f399a9b45ea31c3dfa2276f15a2c3f00afff6e176e8"
  end

  resource "httpx" do
    url "https://files.pythonhosted.org/packages/9a/d5/b4d2c4d397b7c0222635cd069098f232fb5cba31f6749e77b339e263b52c/httpx-0.29.0.tar.gz"
    sha256 "700928ee6c1f4213795e67c47eba8f8553639069fea89199f71d654e38edc593"
  end

  resource "idna" do
    url "https://files.pythonhosted.org/packages/f4/93/83426e4c44739bb1a111a50d9bbb4a6153da9626b0a662a5abf646d95a02/idna-3.22.tar.gz"
    sha256 "136575f565152762663bf6bd8c7f11b78fc2e31c9b7bc2305c5a7bc61b7788ed"
  end

  resource "pyyaml" do
    url "https://files.pythonhosted.org/packages/e8/84/61687654a726c5a28b92f74c70745ee9bf769167e0222135399fe183abbe/pyyaml-6.0.5.tar.gz"
    sha256 "0a4ff1cc504d5eb9d6b29df2b701379809d9a98a6d30c09a0ae135feb9b3b5f4"
  end

  resource "typing-extensions" do
    url "https://files.pythonhosted.org/packages/f6/cc/6253133b5bb138fc3306cebfbda2c520f545d36b5be2c7255cc528bb45d6/typing_extensions-4.16.0.tar.gz"
    sha256 "dc983d19a509c94dba722ee6abd33940f7c05a89e243c47e907eb4db6f1a43e5"
  end

  def install
    virtualenv_install_with_resources
  end

  def caveats
    <<~EOS
      Install the companion osxphotos command, which this formula does not include:
        pipx install osxphotos

      Then run the guided setup:
        cas setup

      Each upgrade of cloudalbumsync or Python can change the Python binary that
      holds your macOS privacy grants. After an upgrade, run:
        cas doctor
      Grant access again to every binary it lists, then run:
        cas launchd install

      The cloudalbumsync-mcp command does not work from this formula, because the
      MCP packages are not included. To use the MCP server, install with pipx instead:
        pipx install "cloudalbumsync[mcp]"

      For a clean uninstall, remove the LaunchAgents before the formula:
        cas launchd uninstall
        brew uninstall cloudalbumsync
      These folders remain. The spool can hold photos that are not on your NAS yet,
      so check it before you delete anything:
        ~/.config/cloudalbumsync
        ~/Library/Application Support/CloudAlbumSync
        ~/Library/Caches/CloudAlbumSync/spool
    EOS
  end

  test do
    assert_match "Overall: OK", shell_output("#{bin}/cas status --sandbox")
  end
end

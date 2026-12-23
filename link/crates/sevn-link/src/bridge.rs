//! Unix-socket bridge between sevnd and sevn-link (plan 0065 D2).

use sevn_link_proto::{
    Frame, HELLO_VERSION, ProtoError, decode_frame, encode_frame, validate_hello,
};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::UnixStream;
use tracing::debug;

use crate::config::Config;

#[derive(Debug, thiserror::Error)]
pub enum BridgeError {
    #[error("unix socket: {0}")]
    Io(#[from] std::io::Error),
    #[error("frame codec: {0}")]
    Proto(#[from] ProtoError),
    #[error("peer closed before hello")]
    MissingHello,
}

pub async fn write_frame<W: AsyncWrite + Unpin>(
    writer: &mut W,
    frame: &Frame,
) -> Result<(), BridgeError> {
    let bytes = encode_frame(frame)?;
    writer.write_all(&bytes).await?;
    writer.flush().await?;
    Ok(())
}

pub async fn read_frame<R: AsyncRead + Unpin>(
    reader: &mut R,
) -> Result<Option<Frame>, BridgeError> {
    let mut prefix = [0_u8; 4];
    match reader.read_exact(&mut prefix).await {
        Ok(_) => {}
        Err(err) if err.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(err) => return Err(BridgeError::Io(err)),
    }
    let len = u32::from_be_bytes(prefix) as usize;
    if len > sevn_link_proto::MAX_FRAME_BYTES {
        return Err(ProtoError::TooLarge {
            len,
            max: sevn_link_proto::MAX_FRAME_BYTES,
        }
        .into());
    }
    let mut body = vec![0_u8; len];
    reader.read_exact(&mut body).await?;
    let mut full = Vec::with_capacity(4 + len);
    full.extend_from_slice(&prefix);
    full.extend_from_slice(&body);
    Ok(Some(decode_frame(&full)?))
}

/// Connect to the host socket, exchange `hello`, and serve frames until disconnect.
pub async fn run(config: Config) -> Result<(), BridgeError> {
    let stream = UnixStream::connect(&config.sock).await?;
    let (mut reader, mut writer) = stream.into_split();
    write_frame(
        &mut writer,
        &Frame::Hello {
            version: HELLO_VERSION,
        },
    )
    .await?;
    let hello = read_frame(&mut reader)
        .await?
        .ok_or(BridgeError::MissingHello)?;
    validate_hello(&hello)?;
    debug!("hello exchanged");
    while read_frame(&mut reader).await?.is_some() {}
    Ok(())
}
